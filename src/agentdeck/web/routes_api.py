"""Machine-oriented local API for agents, dispatchers, and dashboard controls."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from .. import error_reporting, gh_cli, issue_context
from ..chat_jobs import named_job
from ..models import (
    MUTE_SOURCE_BOSS,
    Capability,
    IssueRef,
    PollerReviewVerdict,
    PullRequestRef,
    Session,
)
from ..providers import PROVIDERS, account_health, pending_interaction_for
from ..providers.codex.web_only import ensure_research_cwd
from ..providers.usage import shared_cache_dir
from ..public_origin import public_origin
from ..restart_nudge import NUDGE_MESSAGE, RestartNudgeRegistry
from ..state import OPERATOR_PRESENCE_IDLE_AFTER_S
from ..titles import MAX_TITLE_CHARS, normalize_agent_title, title_evidence_signature
from ..wake_on import (
    KIND_COMMIT,
    KIND_DEPLOYMENT,
    WATCH_UNAVAILABLE,
    WakeRequest,
    WakeRequestError,
    parse_request,
)
from ..worker_cuts import repository_of
from .deps import (
    chat_jobs,
    delegation_account,
    get_accounts,
    get_config,
    get_control_db,
    get_db,
    get_injector,
    get_state,
    report_job,
    require_access,
    resolve_chat_key,
    resolve_current_leg,
    resolve_session,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", dependencies=[Depends(require_access)])


def _presence_payload(request: Request) -> dict:
    presence = get_state(request).operator_presence()
    return {
        "status": presence.status,
        "last_input_at": presence.last_input_at,
        "idle_for_s": presence.idle_for_s,
        "idle_after_s": OPERATOR_PRESENCE_IDLE_AFTER_S,
    }


@router.get("/presence")
async def get_presence(request: Request) -> dict:
    """Expose the single operator's dashboard-input recency."""
    return _presence_payload(request)


class PagePresence(BaseModel):
    page: str = Field(min_length=1, max_length=80)
    seq: int = Field(gt=0)
    work: str = ""
    leg: str = ""
    work_idle: float = Field(ge=0)
    chat_idle: float = Field(ge=0)
    input: bool = False


@router.post("/presence")
async def report_presence(request: Request, report: PagePresence | None = None) -> dict:
    """Record real browser input; the server clock is authoritative."""
    state = get_state(request)
    if report:
        state.report_page("w:" + report.page, report.seq, report.work, "", report.work_idle)
        state.report_page("c:" + report.page, report.seq, "", report.leg, report.chat_idle)
    if not report or report.input:
        state.report_operator_input()
    return _presence_payload(request)


class DelegationRequest(BaseModel):
    cwd: str
    message: str
    account_key: str | None = None
    sandbox: Literal["read-only", "workspace-write"] = "workspace-write"
    model: str | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max", "ultra"] | None = None
    # Codex approval policy. Human-initiated delegations default to "on-request"
    # (Codex asks before commands it deems risky); an autonomous caller (e.g. an
    # unattended worker) passes "never" so it runs without prompts.
    approval_policy: Literal["untrusted", "on-failure", "on-request", "never"] = "on-request"
    # Who started this delegation, so the child nests under it instead of
    # becoming its own top-level chat and its own Deckhand handoff.
    # ``parent_session_id`` is whatever identity the caller could read for
    # itself: a raw provider session id (CLAUDE_CODE_SESSION_ID) or a full
    # session key (AGENTDECK_SESSION_KEY). ``parent_session_token`` is the
    # deck-minted session token, resolved here — it is the only self-identity a
    # Codex chat has, since Codex threads share one process and cannot carry
    # per-thread environment.
    parent_session_id: str | None = None
    parent_session_token: str | None = None


class WebOnlyDelegationRequest(BaseModel):
    """A Codex chat that can only search and read the web (#4381): no shell, files, MCP
    servers or sub-agents, in an empty folder the deck picks.

    Its own route rather than a field on ``DelegationRequest``: a web process that
    predates the lock would ignore an unknown field and start an open chat, while an
    unknown route answers 404 or 405 and starts nothing.
    """

    message: str
    account_key: str | None = None
    model: str | None = None
    effort: str | None = None
    parent_session_id: str | None = None
    parent_session_token: str | None = None


def _delegation_parent_session(
    request: Request, body: DelegationRequest
) -> str | None:
    """The parent identity to record for this delegation, if any.

    An explicit id wins, because only the caller knows whose behalf it acts on;
    otherwise the session token is resolved against the binding the deck made
    when it started that chat. An unresolvable token is logged rather than
    refused: parentage is bookkeeping, and failing the delegation over it would
    be worse than the missing nesting — but it must not pass silently, which is
    exactly how fan-out waves ended up as one Deckhand handoff per child.
    """
    if body.parent_session_id:
        return body.parent_session_id
    if not body.parent_session_token:
        return None
    resolved = get_state(request).session_key_for_token(body.parent_session_token)
    if resolved is None:
        log.warning(
            "delegation named a parent session token that is bound to no session;"
            " the delegated chat will stay top-level in session history and out of"
            " Deckhand"
        )
    return resolved


def _interaction_payload(interaction) -> dict | None:
    return interaction.answer_json() if interaction is not None else None


def _require_transcript_session(request: Request, session_key: str):
    account, session, provider = resolve_session(request, session_key)
    if Capability.TRANSCRIPT not in session.capabilities:
        raise HTTPException(status_code=404, detail="transcript unavailable")
    return account, session, provider


# --- whole-deck state -------------------------------------------------
# These projections are intentionally narrow.  The local control plane is
# unauthenticated, so exposing a read API is not a reason to mirror every
# provider/process field or the latest conversation prose.  The session key
# links callers to the existing per-session surfaces when they need depth.


def _session_summary(session: Session) -> dict:
    # Keep this JSON-native instead of running FastAPI's recursive encoder once
    # per session.  A real deck has around a thousand rows; the direct shape is
    # materially cheaper and stays comfortably in the memory-read cost class.
    return {
        "key": session.key,
        "session_url": session.detail_path,
        "account_key": session.account_key,
        "status": session.status.value,
        "display_state": session.display_state,
        "title": session.display_title,
        "cwd": str(session.cwd) if session.cwd is not None else None,
        "thinking": session.thinking,
        "stalled": session.stalled,
        # Published beside `stalled` because it is the case `stalled` cannot
        # reach: a turn that failed instead of replying leaves nothing running,
        # so no timer fires and an unattended reader sees a resting chat (#778).
        "turn_failed": session.turn_failed,
        # Diagnostics, not depth: descendant work promotes an ancestor to
        # Working, so a watcher that sees a chat stuck on `thinking` cannot
        # otherwise name the descendant responsible for it (#791).
        "subagent_count": session.subagent_count,
        "activity": session.activity,
        "waiting": session.is_waiting,
        "worker_type": session.worker_type,
        "parent_session_key": session.parent_session_key,
        "is_delegated": session.is_delegated,
        "issue_url": session.issue_url,
        "issue_status": session.issue_status,
        "issues": [
            {
                "repository": issue.repository,
                "number": issue.number,
                "url": issue.url,
            }
            for issue in session.issues
        ],
        "started_at": session.started_at.isoformat() if session.started_at else None,
        "last_activity": (
            session.last_activity.isoformat() if session.last_activity else None
        ),
        "last_progress": (
            session.last_progress.isoformat() if session.last_progress else None
        ),
        "capabilities": sorted(capability.value for capability in session.capabilities),
        "pull_requests": [
            {
                "repository": pull.repository,
                "number": pull.number,
                "url": pull.url,
            }
            for pull in session.pull_requests
        ],
    }


@router.get("/sessions")
async def list_sessions(request: Request) -> JSONResponse:
    state = get_state(request)
    return JSONResponse(
        {
            "sessions": [
                _session_summary(session) for session in state.all_shown()
            ]
        }
    )


class SessionReviewVerdictBody(BaseModel):
    """A verdict from a review the deck started for one commit (#1127)."""

    repo: str = Field(min_length=1, max_length=200)
    sha: str = Field(min_length=7, max_length=64)
    verdict: Literal["pass", "changes-needed"]
    pull_request: str = Field(default="", max_length=200)


@router.post("/review-verdicts")
async def record_review_verdict(request: Request, body: SessionReviewVerdictBody) -> dict:
    """Keep what a review the deck started decided about one commit (#1127).

    The same record and the same table a poller merge review used until #3732: a verdict is
    about a commit, and where the review came from does not change which commit it read. What
    differs is ``result`` — nothing released or handed back on the strength of this
    one, so it records ``none`` rather than borrowing a release word it did not earn.

    The reviewer is an ordinary agent, so the vocabulary is closed: `pass` or
    `changes-needed`, the two words the poller's own reviewers report.
    """
    state = get_state(request)
    stored = True
    now = datetime.now(UTC)
    state.record_review_verdict(
        PollerReviewVerdict(
            repo=body.repo,
            sha=body.sha,
            verdict=body.verdict,
            result="none",
            pull_request=body.pull_request,
            reviewed_at=now,
            recorded_at=now,
        )
    )
    return {"recorded": True, "stored": stored, "repo": body.repo, "sha": body.sha}


@router.get("/poller/review-verdicts")
async def get_poller_review_verdicts(
    request: Request, limit: int = 200, repo: str = ""
) -> dict:
    """The recorded review history, newest first."""
    verdicts = get_db(request).load_poller_review_verdicts(
        limit=max(1, min(int(limit), 1000)), repo=repo or None
    )
    return {"review_verdicts": jsonable_encoder(verdicts)}


@router.get("/sessions/{session_key}/interaction")
async def get_session_interaction(request: Request, session_key: str) -> dict:
    """This session's actionable interaction, in the shape needed to answer it.

    Deliberately per-session rather than a field on ``/api/sessions``: the read
    is a live provider call, and a real deck lists around a thousand rows.

    An agent speaking through the answer route needs the interaction id and the
    per-question ids, and only the HTML partial used to carry them. Without this
    a reply to a pending question went out as an ordinary injected message, sat
    in the worker's queue, and arrived after the boss answered (#590).
    """
    account, session, provider = resolve_current_leg(request, session_key)
    session_key = session.key
    return {
        "interaction": _interaction_payload(provider.pending_interaction(account, session)),
        "answer_url": f"/sessions/{session.key}/interaction",
    }


@router.get("/usage")
async def get_usage(request: Request) -> dict:
    from .render import usage_gap

    state = get_state(request)
    gap = usage_gap(request.app.state.accounts, state)
    cache_dir = shared_cache_dir(request.app.state.config.usage.shared_cache_dir)
    return {
        "stale_after_s": state.usage_stale_after_s,
        # The top bar's figure for all accounts together, which the owner calls token
        # pressure or token pace (#6171); None when no account's week can be read.
        "token_pressure_hours": gap.hours if gap else None,
        # ``full``: why the account cannot run a turn now, or "" (#6894), for the programs
        # that pick an account by these rows.
        "usage": [
            {
                **jsonable_encoder(state.usage[account_key]),
                "full": account_health.full_now(cache_dir, account_key, state.usage[account_key]),
            }
            for account_key in sorted(state.usage)
        ],
    }


@router.get("/host-stats")
async def get_host_stats(request: Request) -> dict:
    return {"host_stats": jsonable_encoder(get_state(request).host_stats)}


@router.get("/git-context")
async def get_git_context(request: Request) -> dict:
    state = get_state(request)
    contexts = request.app.state.assistant.contexts
    return {
        "git_context": {
            session.key: contexts[session.key].as_json()
            for session in state.all_sessions()
            if session.key in contexts
        }
    }


@router.get("/issues")
async def get_issues(request: Request, refresh: bool = False) -> dict:
    """Open issues in every repository the poller manifests declare.

    Read this instead of running ``gh`` — the deck already resolved it through
    the shared, rate-limited GitHub cache. ``complete: false`` means the deck
    could not look, never that nothing is pending; ``unknown`` names which
    repositories that applies to.
    """
    backlog = await request.app.state.issues.resolve(force=refresh)
    return {"issues": backlog.as_json()}


@router.get("/pending")
async def get_pending(request: Request, refresh: bool = False) -> dict:
    """Every pending item, joined across chats, GitHub issues, and board cards.

    A waiting chat, its issue, and its board card are one item here and three
    rows elsewhere; they are joined on repository plus issue number, taken from
    registered issue links and ``agent/issue-<n>`` branch names. Grouping is not
    stored — it is prose a reader produces from this list.
    """
    view = await _pending_view(request, refresh=refresh)
    return {"pending": view.as_json()}


async def _pending_view(request: Request, *, refresh: bool = False):
    state = get_state(request)
    backlog = await request.app.state.issues.resolve(force=refresh)
    return issue_context.join_pending(
        backlog,
        state.all_shown(),
        request.app.state.assistant.contexts,
        attention_report_for=state.attention_report_for,
    )


@router.get("/sessions/{session_key}/transcript-check")
async def transcript_check(request: Request, session_key: str, expect: str = "") -> dict:
    """Whether the deck's own reader parses this transcript cleanly (#3205).

    The CLI upgrade's check chat asks for one word and reads it back here, through the
    reader the deck renders with, so a CLI that changed its transcript shape fails the
    check. Only counts and a yes/no come back: this API mirrors no conversation prose.
    """
    account, session, provider = _require_transcript_session(request, session_key)
    detail = await provider.load_transcript(account, session)
    replies = [event for event in detail.events if event.role == "assistant"]
    return {
        "session_key": session_key,
        "total_events": detail.total_events,
        "skipped": detail.skipped,
        "replied": any(not event.failed and (event.text or "").strip() for event in replies),
        "failed": any(event.failed for event in replies),
        "found": bool(expect)
        and any(expect in (event.text or "") for event in replies if not event.failed),
    }


# --- session self-identification ------------------------------------------
# A Codex thread never learns its own session key from the environment, and a
# freshly spawned Claude worker has none on its first turn. The deck therefore
# mints a token before starting the session, hands it to the agent inside the
# instructions it already injects, and binds it here once the provider returns
# an id. This is a loopback-only identity lookup, not an authorization secret.


async def _message_clients(request: Request, session_key: str) -> list[str]:
    """The clients whose messages this chat may read (#6473).

    Its project is the repository of the Work the deck started in it, else of the folder it
    runs in. Empty shows it nothing. Issues a chat registered itself do not count: they would
    open another client.
    """
    from ..work import WorkRef
    from .routes_controller import controller_store

    state = get_state(request)
    messages = request.app.state.config.messages
    if not messages.clients:
        return []
    try:
        work = controller_store(request).work_of_session(
            session_key, state.chat_identity_key(session_key)
        )
    except sqlite3.Error:
        return []  # unread, its folder could be another client's
    ref = WorkRef.from_work_id(work) if work else None
    if ref is not None:
        return messages.clients_of(ref.repository)
    session = state.sessions.get(session_key)
    if session is None or session.cwd is None:
        return []
    repository = await asyncio.to_thread(repository_of, str(session.cwd))
    return messages.clients_of(repository) if repository else []


@router.get("/sessions/by-token/{token:path}")
async def session_for_token(request: Request, token: str) -> dict:
    # A path: a Work Controller start's token is ``wc-start:github_issue:owner/repo#n`` (#5868).
    session_key = get_state(request).session_key_for_token(token)
    if session_key is None:
        raise HTTPException(status_code=404, detail="unknown session token")
    session = get_state(request).sessions.get(session_key)
    chat_path = get_state(request).chat_path_for_session(session_key)
    # The same lookup a worker already makes for its key now also tells it this
    # deck's public address, so it can link a file or register its own session
    # URL without guessing a domain (#1838). Empty when no address is known.
    origin = public_origin()
    # `agentdeck job submit --verification` proves this chat's one Work (#2154); a chat in
    # several gets them all as ``works``, and `--work` picks one (#3392).
    works = chat_jobs(request, session_key)
    return {
        "session_key": session_key,
        "work_id": works[0] if len(works) == 1 else "",
        "works": list(works),
        "session_url": chat_path,
        "message_clients": await _message_clients(request, session_key),
        "public_origin": origin,
        "public_session_url": f"{origin}{chat_path}" if origin and chat_path else "",
        # Absent while a just-started session has not been scanned in yet. Until
        # then only the routes that store rows under the key accept it — title,
        # issues, pull-requests, restart-nudge and a Work's reports (#2627, #6734); the rest
        # answer "unknown session" until the first scan.
        "display_title": session.display_title if session is not None else None,
    }


# --- registered pull requests --------------------------------------------
# A session's pull requests are exactly the ones registered here, so the chat
# that did the work decides what belongs to it. Nothing is inferred from
# transcript text or from whichever branch a shared checkout sits on.


class AgentBody(BaseModel):
    """What an agent sends about its own chat. A field this address does not take is refused
    by name (#6732): ignored, a misspelt one read as saved, or emptied the list it meant."""

    @model_validator(mode="before")
    @classmethod
    def _known_fields_only(cls, data: Any) -> Any:
        unknown = sorted(set(data) - set(cls.model_fields)) if isinstance(data, dict) else []
        if unknown:
            log.info("%s refused unknown fields: %s", cls.__name__, ", ".join(unknown)[:200])
            raise ValueError(
                f"unknown field {', '.join(unknown)}; this address takes"
                f" {', '.join(cls.model_fields)}. Nothing was saved."
            )
        return data


class PullRequestsRequest(AgentBody):
    pull_requests: list[str]  # required: a body without it must not empty the list
    # The Work the newly listed pull requests are for (#3392); see ``PullRequestRequest``.
    work_id: str = ""


class PullRequestRequest(AgentBody):
    pull_request: str
    # The Work this pull request is for (#3392): a ``work_id`` or ``owner/repo#n`` of an
    # issue this chat registered. Needed only by a chat in several Works.
    work_id: str = ""
    # The pull request this one fixes the review findings of, one its Work shipped with
    # Ship now (#4212 review): the Work's issue then stays open until this one merges.
    fixes: str = ""


class IssuesRequest(AgentBody):
    issues: list[str]


class IssueRequest(AgentBody):
    issue: str


def _issue_ref(value: str) -> IssueRef:
    ref = IssueRef.parse(value)
    if ref is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"issue must be a github.com issue URL or owner/repo#number; got {value!r}"
            ),
        )
    return ref


def _issues_payload(session_key: str, refs: tuple[IssueRef, ...]) -> dict:
    return {
        "session_key": session_key,
        "issues": [
            {"repository": ref.repository, "number": ref.number, "url": ref.url}
            for ref in refs
        ],
    }


@router.get("/sessions/{session_key}/issues")
async def list_session_issues(request: Request, session_key: str) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    return _issues_payload(session_key, get_state(request).issues_for(session_key))


class PlannedResetRequest(BaseModel):
    at: str = Field(max_length=64)


def _planned_reset_account(request: Request, account_key: str):
    account = next((item for item in get_accounts(request) if item.key == account_key), None)
    if account is None:
        raise HTTPException(status_code=404, detail="unknown account")
    return account


def _set_planned_reset(request: Request, account_key: str, text: str) -> dict:
    from .. import planned_reset

    account = _planned_reset_account(request, account_key)
    try:
        at = planned_reset.apply(get_db(request), get_state(request), account.key, text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"account": account.key, "at": at.isoformat() if at else None}


@router.get("/accounts/{account_key}/planned-reset")
async def get_planned_reset(request: Request, account_key: str) -> dict:
    """This account's planned usage reset while it is still ahead (#3379)."""
    account = _planned_reset_account(request, account_key)
    at = get_db(request).planned_resets().get(account.key)
    return {"account": account.key, "at": at.isoformat() if at else None}


@router.put("/accounts/{account_key}/planned-reset")
async def put_planned_reset(
    request: Request, account_key: str, body: PlannedResetRequest
) -> dict:
    """Plan a usage reset: ``HH:MM`` or an ISO date and time; no zone means the host's (#3379)."""
    if not body.at.strip():
        raise HTTPException(status_code=400, detail="give a time; DELETE clears the plan")
    return _set_planned_reset(request, account_key, body.at)


@router.delete("/accounts/{account_key}/planned-reset")
async def delete_planned_reset(request: Request, account_key: str) -> dict:
    return _set_planned_reset(request, account_key, "")


@router.put("/sessions/{session_key}/issues")
async def put_session_issues(
    request: Request, session_key: str, body: IssuesRequest
) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    refs = [_issue_ref(value) for value in body.issues]
    state = get_state(request)
    await state.sure(lambda: state.set_issues(session_key, refs))
    return _issues_payload(session_key, state.issues_for(session_key))


@router.post("/sessions/{session_key}/issues")
async def add_session_issue(
    request: Request, session_key: str, body: IssueRequest
) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    ref = _issue_ref(body.issue)
    state = get_state(request)
    await state.sure(lambda: state.add_issue(session_key, ref))
    return _issues_payload(session_key, state.issues_for(session_key))


@router.delete("/sessions/{session_key}/issues")
async def delete_session_issue(request: Request, session_key: str, issue: str) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    ref = _issue_ref(issue)
    state = get_state(request)
    await state.sure(lambda: state.remove_issue(session_key, ref))
    return _issues_payload(session_key, state.issues_for(session_key))


class CloseCheckRequest(BaseModel):
    issue: str
    session_key: str = ""
    session_id: str = ""


@router.post("/works/close-check")
async def close_check(request: Request, body: CloseCheckRequest) -> dict:
    """Advisory only. Never authorize a write based on a caller-supplied identity."""
    from ..chat_owners import owner_of_issue

    state = request.app.state.app_state
    ref = _issue_ref(body.issue)
    owner = owner_of_issue(state, ref.repository, ref.number)
    if not owner:
        return {"current": False}
    # Includes the link before the first scan, and follows a later hand-back (#1501).
    chat = state.chat_by_id(owner[0])
    first = chat.legs[0] if chat and chat.legs else owner[0]
    current = state.sessions.get(state.chat_current_session_key(first))
    if current is None:
        return {"current": None}
    if body.session_key:
        return {"current": current.key == body.session_key}
    matches = [s.key for s in state.sessions.values() if s.session_id == body.session_id]
    if not body.session_id or len(matches) != 1:
        return {"current": None}
    return {"current": matches[0] == current.key}


def _pull_request_ref(value: str) -> PullRequestRef:
    ref = PullRequestRef.parse(value)
    if ref is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"pull request must be a github.com pull URL or owner/repo#number; got {value!r}"
            ),
        )
    return ref


def _pull_requests_payload(session_key: str, refs: tuple[PullRequestRef, ...]) -> dict:
    return {
        "session_key": session_key,
        "pull_requests": [
            {"repository": ref.repository, "number": ref.number, "url": ref.url}
            for ref in refs
        ],
    }


@router.get("/sessions/{session_key}/pull-requests")
async def list_session_pull_requests(request: Request, session_key: str) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    return _pull_requests_payload(
        session_key, get_state(request).pull_requests_for(session_key)
    )


@router.put("/sessions/{session_key}/pull-requests")
async def put_session_pull_requests(
    request: Request, session_key: str, body: PullRequestsRequest
) -> dict:
    """Replace the whole list — the session states which PRs are now its own."""
    named, _session = resolve_chat_key(request, session_key)
    refs = [_pull_request_ref(value) for value in body.pull_requests]
    state = get_state(request)
    before = {ref.identity: ref for ref in state.pull_requests_for(named)}
    # A named Work applies to every listed pull request (#3392). Unnamed, a newly listed one
    # gets the chat's own Work and one already registered keeps its Work, or none if it was
    # registered before Works were recorded.
    if body.work_id or any(ref.identity not in before for ref in refs):
        work = _pull_work(request, named, body.work_id)
        refs = [
            ref
            if ref.identity in before and not body.work_id
            else dataclasses.replace(ref, work_id=work)
            for ref in refs
        ]
    session_key = named
    await state.sure(
        lambda: state.set_pull_requests(session_key, refs, infer=not body.work_id)
    )
    return _pull_requests_payload(session_key, state.pull_requests_for(session_key))


@router.post("/sessions/{session_key}/pull-requests")
async def add_session_pull_request(
    request: Request, session_key: str, body: PullRequestRequest
) -> dict:
    """Register one more PR, so opening a second one needs no read-modify-write."""
    named, _session = resolve_chat_key(request, session_key)
    ref = _pull_request_ref(body.pull_request)
    known = {item.identity: item for item in get_state(request).pull_requests_for(named)}
    if body.work_id or not known.get(ref.identity, ref).work_id:
        ref = dataclasses.replace(ref, work_id=_pull_work(request, named, body.work_id))
    state, infer = get_state(request), not body.work_id
    if body.fixes:
        before = known.get(ref.identity, ref)
        await _register_fix(request, named, ref, before, body.fixes, infer=infer)
    else:
        await state.sure(lambda: state.add_pull_request(named, ref, infer=infer))
    return _pull_requests_payload(named, state.pull_requests_for(named))


async def _register_fix(
    request: Request,
    chat_key: str,
    ref: PullRequestRef,
    known: PullRequestRef,
    fixes: str,
    *,
    infer: bool,
) -> None:
    """Register ``ref`` as the fix of what pull request ``fixes`` shipped with for its Work
    (#4212 review), or 409 when ``fixes`` shipped with Ship now for no Work ``ref`` is for.

    Refused too when ``ref`` is the shipped pull request itself, or has already merged (or
    GitHub cannot say it has not): either would count the findings fixed with no fix merging.
    """
    shipped = _pull_request_ref(fixes)
    work = (ref.work_id or known.work_id).removeprefix("github_issue:")
    named = f"{shipped.repository}#{shipped.number}"
    fix = f"{ref.repository}#{ref.number}"
    if fix.lower() == named.lower():
        raise HTTPException(status_code=409, detail=f"{fix} cannot be the fix of its own findings")
    state = await _pull_state(fix)
    if state != "OPEN":
        raise HTTPException(
            status_code=409,
            detail=(
                f"{fix} is not an open pull request ({state or 'unreadable'}); name an open "
                "pull request that fixes the findings"
            ),
        )
    if not work or not await get_state(request).register_fix(
        chat_key, ref, named, work, infer=infer
    ):
        raise HTTPException(
            status_code=409,
            detail=f"{named} did not ship with Ship now for the Work this pull request is for",
        )


async def _pull_state(ref: str) -> str:
    """GitHub's ``OPEN``/``MERGED``/``CLOSED`` for pull request ``owner/repo#n``, or ``""``
    when it cannot be read."""
    from .. import gh_cli

    repository, _, number = ref.partition("#")
    try:
        code, out = await gh_cli.run(
            ["gh", "pr", "view", number, "--repo", repository, "--json", "state"], timeout=20
        )
        raw = json.loads(out) if code == 0 else None
    except (OSError, TimeoutError, ValueError):
        return ""
    return str(raw.get("state") or "").upper() if isinstance(raw, dict) else ""


def _pull_work(request: Request, chat_key: str, named: str) -> str:
    """The Work a pull request this chat registers is for (#3392), or 409 saying why not.

    The same rule as every report. A chat in no Work registers it for none; a chat in
    several is refused here, at registration, rather than later when it asks for a review.
    """
    if named.strip() and not named_job(named):
        raise HTTPException(
            status_code=422,
            detail=f"work_id must be a Work id or owner/repo#number; got {named!r}",
        )
    return report_job(request, chat_key, named, required=False)


@router.delete("/sessions/{session_key}/pull-requests")
async def delete_session_pull_request(
    request: Request, session_key: str, pull_request: str
) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    ref = _pull_request_ref(pull_request)
    state = get_state(request)
    await state.sure(lambda: state.remove_pull_request(session_key, ref))
    return _pull_requests_payload(session_key, state.pull_requests_for(session_key))


# --- session title --------------------------------------------------------
# The chat may name itself. Historical Deckhand-generated rows remain readable,
# while new writes are session-authored and persist until explicitly deleted.


def _refuse_long_title(title: str, limit: int) -> None:
    if len(title) > limit:
        raise HTTPException(
            status_code=422,
            detail=f"title is longer than {limit} characters (it has {len(title)}); not saved",
        )


class SessionTitleRequest(AgentBody):
    title: str


def _title_payload(request: Request, session_key: str) -> dict:
    state = get_state(request)
    session = state.sessions.get(session_key)
    record = state.generated_title_for(session_key)
    return {
        "session_key": session_key,
        "title": record.title if record is not None else None,
        "display_title": session.display_title if session is not None else None,
        "native_title": session.title if session is not None else None,
        "source": record.source if record is not None else None,
    }


@router.get("/sessions/{session_key}/title")
async def get_session_title(request: Request, session_key: str) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    return _title_payload(request, session_key)


@router.put("/sessions/{session_key}/title")
async def put_session_title(
    request: Request, session_key: str, body: SessionTitleRequest
) -> dict:
    session_key, session = resolve_chat_key(request, session_key)
    title = normalize_agent_title(session, body.title, cut=False)
    if title is None:
        raise HTTPException(status_code=422, detail="title must not be empty")
    _refuse_long_title(title, MAX_TITLE_CHARS)
    # Nothing reads the signature back; a chat not scanned yet has no prompts to sign.
    signature = title_evidence_signature(session) if session is not None else ""
    await get_state(request).save_generated_title(session_key, title, signature, source="agent")
    return _title_payload(request, session_key)


@router.delete("/sessions/{session_key}/title")
async def delete_session_title(request: Request, session_key: str) -> dict:
    """Drop the stored title; the provider-native one shows again.

    A title the operator typed by hand is theirs to undo: this refuses to clear
    one, exactly as the PUT above refuses to overwrite it.
    """
    session_key, _session = resolve_chat_key(request, session_key)
    await get_state(request).drop_generated_title(session_key)
    return _title_payload(request, session_key)


# --- Work resolution --------------------------------------------------------
# The Work's agent writes its Work's summary (#2328): the background and the problem after its
# first look at the issue (#3928), the whole record before review. The Work is one of the
# chat's own (``report_job``), never just what the caller types, and every write replaces its one
# record, so a retried or later write never leaves a duplicate or stale summary behind.


class WorkResolutionRequest(AgentBody):
    problem: str
    # Written early, the parts not known yet are left empty (#3928); only the problem is required.
    background: str = ""
    solution: str = ""
    rationale: str = ""
    correctness: str = ""
    # Which Work, for a chat in several (#2552).
    work_id: str = ""


def _resolution_payload(work_id: str, resolution: Any) -> dict:
    if resolution is None:
        return {"work_id": work_id, "resolution": None}
    return {
        "work_id": work_id,
        "resolution": {
            "background": resolution.background,
            "problem": resolution.problem,
            "solution": resolution.solution,
            "rationale": resolution.rationale,
            "correctness": resolution.correctness,
            "updated_at": (
                resolution.updated_at.isoformat() if resolution.updated_at is not None else None
            ),
            "run_id": resolution.run_id or None,
            "session_key": resolution.session_key or None,
        },
    }


@router.get("/sessions/{session_key}/work-resolution")
async def get_work_resolution(request: Request, session_key: str) -> dict:
    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key)
    resolution = get_control_db(request).work_resolution(work_id)
    return _resolution_payload(work_id, resolution)


@router.put("/sessions/{session_key}/work-resolution")
async def put_work_resolution(
    request: Request, session_key: str, body: WorkResolutionRequest
) -> dict:
    from ..work_resolution import (
        AGENT_WRITES,
        ResolutionError,
        ResolutionRefused,
        WorkResolution,
        normalize_part,
    )

    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key, body.work_id)
    try:
        parts = {
            name: normalize_part(name, getattr(body, name), required=name == "problem")
            for name in ("background", "problem", "solution", "rationale", "correctness")
        }
    except ResolutionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        stored = get_control_db(request).set_work_resolution(
            WorkResolution(work_id, session_key=chat_key, **parts),
            limit=AGENT_WRITES,
        )
    except ResolutionRefused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if stored is None:
        raise HTTPException(status_code=503, detail="the Work resolution could not be stored")
    # An open Work page shows it: announced, so the page's stream reads it (#3228).
    from .work_view import WORK_INPUTS_TOPIC

    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    payload = _resolution_payload(work_id, stored)
    if stored.writes >= AGENT_WRITES:
        # Said on the write that uses the last one up, so the next is not tried and wasted.
        payload["note"] = (
            f"Written {stored.writes} times: a further write is refused unless its solution"
            " part changed (#4726)."
        )
    return payload


# --- Steps for a person ---------------------------------------------------
# What a Work's agent left for a person while it also waits on a timer, a deploy or its own work
# (#5039): root commands, a login, a yes/no question. The Work is under Needs answer with the
# first as its line, also while it waits for something else (#6346, the owner's pick). The agent
# replaces the whole list with each PUT and clears it with an empty one or DELETE; a person's
# own message to the chat clears it as well (``AppState.note_person_message``).

PERSON_STEPS_MAX = 10
PERSON_STEP_CHARS = 300


class PersonStepsRequest(AgentBody):
    steps: list[str] = []
    questions: list[str] = []
    work_id: str = ""  # as on the resolution: which Work, for a chat in several


def _person_items(items: list[str], name: str) -> list[str]:
    kept = [" ".join(item.split()) for item in items if item.strip()]
    if len(kept) > PERSON_STEPS_MAX:
        raise HTTPException(
            status_code=422, detail=f"at most {PERSON_STEPS_MAX} {name} (got {len(kept)})"
        )
    longest = max(map(len, kept), default=0)
    if longest > PERSON_STEP_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"each of {name} at most {PERSON_STEP_CHARS} characters"
            f" (the longest has {longest})",
        )
    return kept


async def _store_person_steps(
    request: Request, session_key: str, body: PersonStepsRequest
) -> dict:
    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key, body.work_id)
    steps = _person_items(body.steps, "steps")
    questions = _person_items(body.questions, "questions")
    chat_id = get_state(request).chat_identity_key(chat_key)
    if not get_control_db(request).set_person_steps(work_id, chat_id, steps, questions):
        raise HTTPException(status_code=503, detail="the steps could not be stored")
    service = getattr(request.app.state, "work_overview", None)
    if service is not None:
        try:
            await service.refresh()
        except Exception:  # noqa: BLE001 -- stored; the next pass shows it
            log.exception("work overview refresh after person steps failed")
    return {"work_id": work_id, "steps": steps, "questions": questions}


@router.get("/sessions/{session_key}/person-steps")
async def get_person_steps(request: Request, session_key: str) -> dict:
    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key)
    steps, questions = get_control_db(request).person_steps().get(work_id, ((), ()))
    return {"work_id": work_id, "steps": list(steps), "questions": list(questions)}


@router.put("/sessions/{session_key}/person-steps")
async def put_person_steps(
    request: Request, session_key: str, body: PersonStepsRequest
) -> dict:
    if not body.model_fields_set & {"steps", "questions"}:
        raise HTTPException(
            status_code=422,
            detail="give steps or questions; an empty list clears them. Nothing was saved.",
        )
    return await _store_person_steps(request, session_key, body)


@router.delete("/sessions/{session_key}/person-steps")
async def delete_person_steps(request: Request, session_key: str, work_id: str = "") -> dict:
    return await _store_person_steps(request, session_key, PersonStepsRequest(work_id=work_id))


# --- Work live check ------------------------------------------------------
# What the Work's agent found when it checked its merged change in the live app (#3141), found
# the same way as the resolution. The deck asks for it once the Work's last pull request
# merged; until it is recorded, the Work's closed issue does not ask a person to finish it: it
# reads "Checking it live — waiting on …" while the agent waits on the deploy, and the agent's
# own turn or the ask for a next step otherwise. Once recorded, the Finish line says what the
# check found.


class LiveCheckRequest(AgentBody):
    result: str
    note: str = ""
    work_id: str = ""  # as on the resolution: which Work, for a chat in several


def _live_check_payload(work_id: str, check: Any) -> dict:
    if check is None:
        return {"work_id": work_id, "live_check": None}
    return {
        "work_id": work_id,
        "live_check": {
            "result": check.result,
            "note": check.note,
            "checked_at": check.checked_at.isoformat() if check.checked_at else None,
            "session_key": check.session_key or None,
        },
    }


@router.get("/sessions/{session_key}/live-check")
async def get_live_check(request: Request, session_key: str) -> dict:
    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key)
    return _live_check_payload(work_id, get_control_db(request).work_live_check(work_id))


@router.put("/sessions/{session_key}/live-check")
async def put_live_check(request: Request, session_key: str, body: LiveCheckRequest) -> dict:
    from ..work_resolution import ResolutionError, normalize_live_check

    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key, body.work_id)
    try:
        result, note = normalize_live_check(body.result, body.note)
    except ResolutionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    stored = get_control_db(request).set_work_live_check(work_id, result, note, chat_key)
    if stored is None:
        raise HTTPException(status_code=503, detail="the live check could not be stored")
    from .routes_controller import wake_controller

    await wake_controller(request, work_id)
    await _refresh_works(request)
    return _live_check_payload(work_id, stored)


# --- Work title -----------------------------------------------------------
# The name a worker gives its Work when it files its report (#2474), found the same way as the
# resolution above. It is kept apart from the name the operator typed on the Work page, which
# always wins: a worker can neither replace nor clear it, and the reply's ``source`` says
# which one shows. The GitHub issue is never renamed.


class WorkTitleRequest(AgentBody):
    title: str
    work_id: str = ""  # as on the resolution: which Work, for a chat in several


def _work_title_payload(request: Request, work_id: str) -> dict:
    db = get_control_db(request)
    custom = db.work_titles().get(work_id, "")
    agent = db.work_agent_titles().get(work_id, "")
    shown = custom or agent
    return {
        "work_id": work_id,
        "title": shown or None,
        "agent_title": agent or None,
        "source": ("user" if custom else "agent") if shown else None,
    }


async def _refresh_works(request: Request) -> None:
    service = getattr(request.app.state, "work_overview", None)
    if service is None:
        return
    try:
        await service.refresh()
    except Exception:  # noqa: BLE001 -- the name is recorded; the next pass shows it
        log.exception("work overview refresh after a worker renamed its Work failed")


@router.get("/sessions/{session_key}/work-title")
async def get_work_title(request: Request, session_key: str) -> dict:
    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key)
    return _work_title_payload(request, work_id)


@router.put("/sessions/{session_key}/work-title")
async def put_work_title(request: Request, session_key: str, body: WorkTitleRequest) -> dict:
    from ..work_resolution import MAX_TITLE, normalize_title

    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key, body.work_id)
    _refuse_long_title(" ".join(body.title.split()), MAX_TITLE)
    title = normalize_title(body.title)
    if not title:
        raise HTTPException(status_code=422, detail="title must not be empty")
    if not get_control_db(request).set_work_agent_title(work_id, title, chat_key):
        raise HTTPException(status_code=503, detail="the Work title could not be stored")
    await _refresh_works(request)
    return _work_title_payload(request, work_id)


@router.delete("/sessions/{session_key}/work-title")
async def delete_work_title(request: Request, session_key: str) -> dict:
    chat_key, _session = resolve_chat_key(request, session_key)
    work_id = report_job(request, chat_key)
    if not get_control_db(request).set_work_agent_title(work_id, "", chat_key):
        raise HTTPException(status_code=503, detail="the Work title could not be stored")
    await _refresh_works(request)
    return _work_title_payload(request, work_id)


# --- session attention ----------------------------------------------------
# Sessions report only the state; their display title identifies the card and
# the transcript carries the context. AppState scopes the durable report to the
# current user turn.


class SessionAttentionRequest(AgentBody):
    state: Literal["waiting", "finished"]


def _attention_payload(request: Request, session_key: str) -> dict:
    report = get_state(request).attention_report_for(session_key)
    return {
        "session_key": session_key,
        "state": report.state if report is not None else None,
        "updated_at": report.updated_at if report is not None else None,
        "detail": report.detail if report is not None else "",
    }


@router.get("/sessions/{session_key}/attention")
async def get_session_attention(request: Request, session_key: str) -> dict:
    _account, _session, _provider = resolve_current_leg(request, session_key)
    session_key = _session.key
    return _attention_payload(request, session_key)


@router.put("/sessions/{session_key}/attention")
async def put_session_attention(
    request: Request, session_key: str, body: SessionAttentionRequest
) -> dict:
    _account, _session, _provider = resolve_current_leg(request, session_key)
    session_key = _session.key
    state = get_state(request)
    await state.sure(lambda: state.set_attention_report(session_key, body.state))
    return _attention_payload(request, session_key)


@router.delete("/sessions/{session_key}/attention")
async def delete_session_attention(request: Request, session_key: str) -> dict:
    _account, _session, _provider = resolve_current_leg(request, session_key)
    session_key = _session.key
    state = get_state(request)
    await state.sure(lambda: state.clear_attention_report(session_key))
    return _attention_payload(request, session_key)


# --- mute leases (#823) ---------------------------------------------------
# Silence the ordinary attention pushes for a chat somebody is attending. A
# lease, not a flag — it expires on its own, is renewed only while whatever
# granted it still holds, and every uncertainty resolves to unmuted.


class SessionMuteRequest(BaseModel):
    source: Literal[MUTE_SOURCE_BOSS] = MUTE_SOURCE_BOSS


def _mute_payload(request: Request, session_key: str) -> dict:
    lease = get_state(request).mute_lease(session_key)
    return {
        "session_key": session_key,
        "muted": lease is not None,
        "source": lease.source if lease is not None else None,
        "expires_at": lease.expires_at if lease is not None else None,
        "hard_expires_at": lease.hard_expires_at if lease is not None else None,
    }


@router.get("/sessions/{session_key}/mute")
async def get_session_mute(request: Request, session_key: str) -> dict:
    _account, _session, _provider = resolve_current_leg(request, session_key)
    session_key = _session.key
    return _mute_payload(request, session_key)


@router.put("/sessions/{session_key}/mute")
async def put_session_mute(
    request: Request, session_key: str, body: SessionMuteRequest
) -> dict:
    """Open or renew the lease on one chat somebody is attending.

    A chat blocked on a pending interaction unmutes instead of muting. Only the
    boss can answer one of those, so attending it is a contradiction (#590), and
    silencing it is the shape of the #541 incident.
    """
    account, session, provider = resolve_current_leg(request, session_key)
    session_key = session.key
    state = get_state(request)
    if provider.pending_interaction(account, session) is not None:
        state.release_mute_lease(session_key)
        raise HTTPException(
            status_code=409,
            detail=(
                "this chat is blocked on a pending interaction only the boss can"
                " answer; it cannot be babysat"
            ),
        )
    if state.grant_mute_lease(session_key, source=body.source) is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "this chat's mute cap is spent for now; it can be taken on"
                " again once the boss has engaged with the chat"
            ),
        )
    return _mute_payload(request, session_key)


@router.delete("/sessions/{session_key}/mute")
async def delete_session_mute(request: Request, session_key: str) -> dict:
    """End the mute now."""
    _account, _session, _provider = resolve_current_leg(request, session_key)
    session_key = _session.key
    state = get_state(request)
    state.release_mute_lease(session_key)
    return _mute_payload(request, session_key)


# --- post-restart nudges (#453) -------------------------------------------
# Restarting the persistent runtime replaces every owned agent process, so a chat
# that wants to keep working on the freshly deployed code registers here first.
# The registry is a durable file the runtime consumes on boot, not web state: it
# has to survive the restart it is about.


def _nudge_registry(request: Request) -> RestartNudgeRegistry:
    settings = get_config(request).restart_nudge
    return RestartNudgeRegistry(settings.path, ttl_s=settings.ttl_s)


def _nudges_changed(request: Request) -> None:
    """A Work waits on its chat's restart nudge (#5495): the Work cards rebuild on a change."""
    from .work_view import WORK_INPUTS_TOPIC

    get_state(request).bus.publish(WORK_INPUTS_TOPIC)


def _nudge_payload(request: Request, session_key: str) -> dict:
    registry = _nudge_registry(request)
    entry = next(
        (item for item in registry.entries() if item.session_key == session_key), None
    )
    return {
        "session_key": session_key,
        "nudge_on_restart": entry is not None,
        "registered_at": entry.registered_at if entry is not None else None,
        "message": NUDGE_MESSAGE if entry is not None else None,
    }


@router.get("/sessions/{session_key}/restart-nudge")
async def get_session_restart_nudge(request: Request, session_key: str) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    return _nudge_payload(request, session_key)


@router.put("/sessions/{session_key}/restart-nudge")
async def put_session_restart_nudge(request: Request, session_key: str) -> dict:
    """Register this chat for one nudge after the next runtime restart."""
    session_key, _session = resolve_chat_key(request, session_key)
    _nudge_registry(request).register(session_key)
    _nudges_changed(request)
    return _nudge_payload(request, session_key)


@router.delete("/sessions/{session_key}/restart-nudge")
async def delete_session_restart_nudge(request: Request, session_key: str) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    _nudge_registry(request).unregister(session_key)
    _nudges_changed(request)
    return _nudge_payload(request, session_key)


# --- wake on a GitHub event (#2775) ---------------------------------------
# An agent may not poll for a merge, a CI result or a deploy, so it registers the
# wait here and ends its turn; the webhook consumer in ``wake_on`` sends the chat
# one message when the event lands, or when the wait times out. A time wait (#2968)
# has no event: it wakes the chat at the time it names, for long local work.
# A needs-you wait (#3446) wakes the chat once per Work that moves into Needs answer or
# Ready for merge, and stays registered until it is cancelled (#4820: it has no timeout). A Work it
# told of that no longer needs the owner leaves the chat a pending note, waking nothing (#4358).


class WakeOnRequest(AgentBody):
    pull_request: str | None = None
    review: str | None = None
    commit: str | None = None
    deployment: str | None = None
    deck_deploy: str | None = None
    at: str | None = None
    after_minutes: int | None = None
    # Works moving into Needs answer or Ready for merge (#3446): ``all`` or ``owner/repo``,
    # and ``only`` (``answer`` or ``merge``) for one of the two.
    needs_you: str | None = None
    only: str | None = None
    waiting_for: str | None = None
    name: str | None = None
    timeout_minutes: int | None = None
    # The Work the wait is for (#4272): a Work id or ``owner/repo#n``. A chat directly in
    # several Works names it, so the wait keeps only that Work current.
    work_id: str | None = None
    # A time wait's check (#4256): {"command": "<shell>", "every_minutes": 60, "cwd": "/abs"},
    # run until the wait's time; it wakes the chat only on exit 0, an error or the deadline.
    check: dict | None = None
    # A watch (#4466): what would be back, in a few words. With ``at`` or ``after_minutes`` and
    # a ``check`` whose exit 0 says the problem is back, the deck reopens the Work's issue.
    watch: str | None = None


def _wake_on_service(request: Request):
    service = getattr(request.app.state, "wake_on", None)
    if service is None or not service.enabled:
        raise HTTPException(
            status_code=409,
            detail="this deck does not receive GitHub webhooks, so it cannot wake a chat on one",
        )
    return service


def _wake_on_payload(request: Request, session_key: str, service) -> dict:
    chat_id = get_state(request).chat_identity_key(session_key)
    return {
        "session_key": session_key,
        "waits": [item.payload() for item in service.registry.for_chat(chat_id)],
    }


@router.get("/sessions/{session_key}/wake-on")
async def get_session_wake_on(request: Request, session_key: str) -> dict:
    session_key, _session = resolve_chat_key(request, session_key)
    return _wake_on_payload(request, session_key, _wake_on_service(request))


@router.post("/sessions/{session_key}/wake-on")
async def post_session_wake_on(
    request: Request, session_key: str, body: WakeOnRequest
) -> dict:
    """Wake this chat once when the named GitHub event lands, its wait times out, or the
    time a time wait names comes."""
    session_key, _session = resolve_chat_key(request, session_key)
    if body.watch is not None:
        raise HTTPException(status_code=503, detail=WATCH_UNAVAILABLE)
    service = _wake_on_service(request)
    try:
        fields = parse_request(**body.model_dump())
    except WakeRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    seen: dict = {}
    if fields.get("kind") == KIND_DEPLOYMENT:
        # The deploys the deck already stored for it (#3584), so the agent never reads the
        # GitHub deployments API, which the App cannot read in every organization. A success
        # for the named commit is already here: there is nothing to wait for.
        latest, done = await asyncio.to_thread(
            service.seen_deployments,
            fields["repository"],
            sha=fields.get("sha", ""),
            name=fields.get("name", ""),
        )
        seen = {"latest": [item.payload() for item in latest]}
        if done is not None:
            return {
                **_wake_on_payload(request, session_key, service),
                **seen,
                "already_happened": True,
                "deployment": done.payload(),
            }
        if fields.get("name") and fields.get("sha"):
            # A named deploy can also end as a commit status or a check run (#4662), which
            # ``seen_deployments`` does not read. Only with a commit: a wait without one is
            # about later deploys, and a probe has no registration time to drop older ones.
            wanted = {key: value for key, value in fields.items() if key != "timeout_s"}
            probe = WakeRequest(id="", session_key=session_key, chat_id="", **wanted)
            ended = await asyncio.to_thread(service.seen_deploy_result, probe)
            if ended is not None and ended.state == "success":
                return {
                    **_wake_on_payload(request, session_key, service),
                    **seen,
                    "already_happened": True,
                    "result": ended.summary,
                }
            if ended is not None:
                # No second delivery will come for it, so the reply says it now; the wait is
                # still kept, for a deploy run again.
                seen["already_failed"] = ended.summary
    if fields.get("kind") == KIND_COMMIT:
        # A result already stored for the commit (#3863): the agent's own read of GitHub can
        # lag the webhook, and a second wait on a met check stayed open.
        wanted = {key: value for key, value in fields.items() if key != "timeout_s"}
        probe = WakeRequest(id="", session_key=session_key, chat_id="", **wanted)
        done_ci = await asyncio.to_thread(service.seen_result, probe)
        if done_ci is not None:
            return {
                **_wake_on_payload(request, session_key, service),
                "already_happened": True,
                "result": done_ci.summary,
            }
    try:
        registered = service.register(
            session_key, get_state(request).chat_identity_key(session_key), **fields
        )
    except WakeRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    service.look_now(registered)
    return {
        **_wake_on_payload(request, session_key, service),
        **seen,
        "registered": registered.payload(),
    }


@router.delete("/sessions/{session_key}/wake-on/{id}")
@router.delete("/sessions/{session_key}/wake-on")
async def delete_session_wake_on(
    request: Request, session_key: str, id: str | None = None
) -> dict:
    """Cancel one wait by ``id``, as ``?id=`` or at the end of the address, or every
    wait this chat holds when none is given."""
    session_key, _session = resolve_chat_key(request, session_key)
    service = _wake_on_service(request)
    chat_id = get_state(request).chat_identity_key(session_key)
    held = [item.id for item in service.registry.for_chat(chat_id)]
    if id is not None and id not in held:
        raise HTTPException(
            status_code=404,
            detail=f"no such wait on this chat, which holds: {', '.join(held) or 'none'}",
        )
    service.registry.remove([id] if id is not None else held, outcome="cancelled")
    return _wake_on_payload(request, session_key, service)


# --- ask for a fresh review of a pull request (#3183) ---------------------
# The deck reviews each ready head once by itself. When a person settled a finding without a
# code change, no push will start the next review, so the Work's agent asks for it here. The
# call also registers the chat's wait on the verdict, so its turn may end on it. With
# ``no_verdict`` it asks again because the last review ended without a verdict for the head
# (#3453): the agent does that without asking the owner, under a cap of its own.


#: The longest reason for asking again: it is quoted in the review request, not a document.
@router.post("/sessions/{session_key}/review-request")
async def post_session_review_request(request: Request, session_key: str) -> dict:
    """Ask the Work Controller for one more review of the Work's pull requests (#5822)."""
    from .routes_controller import review_request

    return await review_request(request, session_key)


@router.post("/sessions/{session_key}/design-review")
async def post_session_design_review(request: Request, session_key: str) -> dict:
    """Ask the Work Controller for the review of the Work's ``**Design:**`` comment (#5943)."""
    from .routes_controller import design_review

    return await design_review(request, session_key)


@router.post("/sessions/{session_key}/pre-review-done")
async def post_session_pre_review_done(request: Request, session_key: str) -> dict:
    """The Work agent's Ready: these heads are done and the findings so far handled
    (#5822). The Work Controller checks it against the Work's pull requests."""
    from .routes_controller import ready

    return await ready(request, session_key)


class DeckBugBody(BaseModel):
    # Checked by ``deck_bug.report``, whose refusal says the whole body (#4579).
    topic: str = ""
    expected: str = ""
    observed: str = ""
    pull_request: str = ""
    head: str = ""
    work_id: str = ""  # as on the resolution: which Work, for a chat in several


async def _deck_bug_body(request: Request) -> DeckBugBody:
    """The report's body, read here rather than by FastAPI so that every malformed one, bad
    JSON or a field that is not text included, is refused with the whole body (#4579 review)."""
    from .. import deck_bug

    try:
        raw = await request.json()
    except ValueError:
        raw = None
    fields = DeckBugBody.model_fields
    if not isinstance(raw, dict):
        problem = "the body must be a JSON object"
    else:
        wrong = sorted(n for n in fields if n in raw and not isinstance(raw[n], str))
        problem = f"`{'`, `'.join(wrong)}` must be text" if wrong else ""
    if problem:
        raise HTTPException(status_code=422, detail=f"{problem}. {deck_bug.USAGE}")
    return DeckBugBody(**{n: raw[n] for n in fields if n in raw})


def _deck_bug_board(request: Request) -> Any:
    issues = getattr(request.app.state, "issues", None)
    return issues.read_board() if issues is not None else None


@router.post("/sessions/{session_key}/deck-bug")
async def post_session_deck_bug(request: Request, session_key: str) -> dict:
    """A Work's agent reports that the deck asked for something it thinks is wrong (#4579).

    Filed into AgentDeck's issues by its Poller, folded by ``topic``, without the ownership
    label. Only the report itself runs in a thread: its lock is held across a small file write.
    A chat with a pull request names it or its head, the evidence a report needs.
    """
    from .. import deck_bug

    session_key, _session = resolve_chat_key(request, session_key)
    body = await _deck_bug_body(request)
    state = get_state(request)
    work_id = report_job(request, session_key, body.work_id)
    registered = state.pull_requests_for(session_key)
    if registered and not (body.pull_request or body.head):
        raise HTTPException(
            status_code=422,
            detail=f"name the `pull_request` or `head` the bug is about. {deck_bug.USAGE}",
        )
    pull = ""
    if body.pull_request:
        try:
            ref = _pull_request_ref(body.pull_request)
        except HTTPException as exc:
            raise HTTPException(
                status_code=422, detail=f"{exc.detail}. {deck_bug.USAGE}"
            ) from exc
        if ref.identity not in {held.identity for held in registered}:
            raise HTTPException(
                status_code=409,
                detail=f"this chat has not registered {ref.repository}#{ref.number}",
            )
        pull = f"{ref.repository}#{ref.number}"
    limiter = getattr(request.app.state, "deck_bug_limiter", None)
    if limiter is None:
        raise HTTPException(status_code=503, detail="this deck takes no deck-bug reports")
    try:
        answer = await asyncio.to_thread(
            deck_bug.report,
            limiter, _deck_bug_board(request), session_key=session_key, work_id=work_id,
            topic=body.topic, expected=body.expected, observed=body.observed,
            pull_request=pull, head=body.head,
            revision=str(getattr(request.app.state, "revision", None) or ""),
        )
    except deck_bug.Refused as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    return {"session_key": session_key, **answer}


@router.get("/sessions/{session_key}/deck-bug")
async def get_session_deck_bug(request: Request, session_key: str) -> dict:
    """The agent-reported deck bug topics this deck knows of (#4579), to reuse one."""
    from .. import deck_bug

    session_key, _session = resolve_chat_key(request, session_key)
    found = await asyncio.to_thread(deck_bug.topics, _deck_bug_board(request))
    return {"session_key": session_key, **found}


# --- deck-owned Claude workers -------------------------------------------
# Thin TCP-surface proxy to the runtime service (which owns worker processes
# over a Unix socket), so external callers — e.g. a board poller — drive
# workers without touching the socket. Keys are opaque and travel in the body.


class WorkerKeyRequest(BaseModel):
    key: str


class ArtifactReadRequest(BaseModel):
    card: str = Field(min_length=1, max_length=512)
    stream: Literal["stdout", "stderr"] | None = None
    offset: int = Field(default=0, ge=0)
    max_bytes: int | None = Field(default=None, gt=0, le=1024 * 1024)


def _artifact_session_token(request: Request, session_key: str) -> str:
    token = next(
        (
            value
            for value, bound_session_key in get_state(request).session_tokens.items()
            if bound_session_key == session_key
        ),
        None,
    )
    if token is None:
        raise HTTPException(status_code=404, detail="session artifact access is unavailable")
    return token


@router.post("/sessions/{session_key}/command-artifacts/{artifact_id}/slice")
async def session_command_artifact_slice(
    request: Request,
    session_key: str,
    artifact_id: str,
    body: ArtifactReadRequest,
) -> dict:
    _account, session, _provider = resolve_session(request, session_key)
    session_token = _artifact_session_token(request, session.key)
    if body.stream is None or body.max_bytes is None:
        raise HTTPException(status_code=422, detail="stream and max_bytes are required")
    return await _runtime_proxy(
        request,
        "POST",
        f"/command-artifacts/{artifact_id}/slice",
        json={
            "session_key": session.key,
            "card": body.card,
            "session_token": session_token,
            "stream": body.stream,
            "offset": body.offset,
            "max_bytes": body.max_bytes,
        },
    )


@router.post("/sessions/{session_key}/command-artifacts/{artifact_id}/full")
async def session_command_artifact_full(
    request: Request,
    session_key: str,
    artifact_id: str,
    body: ArtifactReadRequest,
) -> dict:
    _account, session, _provider = resolve_session(request, session_key)
    session_token = _artifact_session_token(request, session.key)
    return await _runtime_proxy(
        request,
        "POST",
        f"/command-artifacts/{artifact_id}/full",
        json={
            "session_key": session.key,
            "card": body.card,
            "session_token": session_token,
        },
    )


@router.get("/jobs")
async def poller_jobs(request: Request) -> dict:
    """Expose the runtime-owned job rows the poller reads verification evidence from (#2154)."""
    return await _runtime_proxy(request, "GET", "/jobs")


@router.get("/jobs/{job_id}")
async def poller_job(request: Request, job_id: str) -> dict:
    """Expose one runtime-owned job without duplicating its configured storage path."""
    return await _runtime_proxy(request, "GET", f"/jobs/{job_id}")


async def _runtime_proxy(
    request: Request, method: str, path: str, json: dict | None = None
) -> dict:
    client: httpx.AsyncClient | None = getattr(request.app.state, "runtime_http", None)
    if client is None:
        raise HTTPException(status_code=503, detail="runtime service not configured")
    try:
        response = await client.request(method, path, json=json)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503, detail=f"claude worker runtime unavailable: {exc}"
        ) from None
    if response.status_code >= 400:
        detail: object = response.text
        if response.headers.get("content-type", "").startswith("application/json"):
            detail = response.json().get("detail", detail)
        raise HTTPException(status_code=response.status_code, detail=detail)
    return response.json()


@router.get("/claude/accounts/{label}/workers")
async def claude_workers(request: Request, label: str) -> dict:
    return await _runtime_proxy(request, "GET", f"/claude/accounts/{label}/workers")


@router.post("/claude/accounts/{label}/interrupt")
async def claude_interrupt(request: Request, label: str, body: WorkerKeyRequest) -> dict:
    return await _runtime_proxy(
        request, "POST", f"/claude/accounts/{label}/interrupt", json=body.model_dump()
    )


# Bounds for the issue/PR text prepended to a read-only delegate's brief (#787): how many
# referenced items are fetched, how many comments each contributes, and how much of each
# body survives. Deliberately generous — the delegate cannot fetch a truncated remainder.
_READ_ONLY_CONTEXT_ITEMS = 4
_READ_ONLY_CONTEXT_COMMENTS = 30
_READ_ONLY_CONTEXT_BODY_CHARS = 8_000


async def _reference_text(target: str) -> str:
    """One referenced issue or PR as readable text, or empty when it cannot be fetched."""
    gh = shutil.which("gh")
    if gh is None:
        return ""
    kind = "pr" if "/pull/" in target else "issue"
    try:
        code, stdout = await gh_cli.run(
            [gh, kind, "view", target, "--json", "title,body,comments"], timeout=20.0
        )
    except (OSError, TimeoutError):
        return ""
    if code != 0 or not stdout.strip():
        return ""
    try:
        data = json.loads(stdout)
    except ValueError:
        return ""
    lines = [
        f"### {target} — {str(data.get('title') or '').strip()}",
        "",
        str(data.get("body") or "").strip()[:_READ_ONLY_CONTEXT_BODY_CHARS],
    ]
    comments = data.get("comments") or []
    for comment in comments[:_READ_ONLY_CONTEXT_COMMENTS]:
        author = ((comment or {}).get("author") or {}).get("login") or "unknown"
        text = str((comment or {}).get("body") or "").strip()
        lines += ["", f"**@{author} commented:**", text[:_READ_ONLY_CONTEXT_BODY_CHARS]]
    if len(comments) > _READ_ONLY_CONTEXT_COMMENTS:
        lines += ["", f"({len(comments) - _READ_ONLY_CONTEXT_COMMENTS} more comments omitted)"]
    return "\n".join(lines)


async def _read_only_delegation_context(request: Request, parent_session: str | None) -> str:
    """The referenced issue/PR text a read-only Codex delegate cannot fetch itself (#787).

    A ``read-only`` Codex sandbox has no network at all — no ``gh``, no loopback — so the
    documented fallback is to hand the ticket text over in the brief. Doing it here makes
    that happen by default instead of by coordinator discipline: the deck already knows the
    parent session's issue link and registered pull requests, and fetches through the same
    credential fallback every other web-process ``gh`` call uses. Every failure degrades to
    "no context prepended", never to a refused delegation.
    """
    if not parent_session:
        return ""
    state = get_state(request)
    session = state.sessions.get(parent_session)
    targets: list[str] = []
    if session is not None:
        targets.extend(issue.url for issue in session.issues)
    for ref in state.pull_requests_for(parent_session):
        url = f"https://github.com/{ref.repository}/pull/{ref.number}"
        if url not in targets:
            targets.append(url)
    sections = []
    for target in targets[:_READ_ONLY_CONTEXT_ITEMS]:
        text = await _reference_text(target)
        if text:
            sections.append(text)
    if not sections:
        return ""
    return (
        "## Referenced work items (fetched for you — your read-only sandbox has no network,"
        " so do not try `gh` or the web for these)\n\n" + "\n\n---\n\n".join(sections)
    )


@router.post("/delegations/web-only", status_code=202)
async def start_web_only_delegation(request: Request, body: WebOnlyDelegationRequest) -> dict:
    return await _start_delegation(
        request,
        DelegationRequest(
            cwd="",
            sandbox="read-only",
            approval_policy="never",
            **body.model_dump(),
        ),
        web_only=True,
    )


@router.post("/delegations", status_code=202)
async def start_delegation(request: Request, body: DelegationRequest) -> dict:
    return await _start_delegation(request, body, web_only=False)


async def _start_delegation(request: Request, body: DelegationRequest, *, web_only: bool) -> dict:
    account = delegation_account(request, body.account_key)
    provider = PROVIDERS[account.provider_id]
    if body.effort is not None and not provider.is_valid_effort(body.effort):
        raise HTTPException(status_code=422, detail="invalid effort")
    if web_only:
        if account.provider_id != "codex":
            raise HTTPException(status_code=422, detail="a web-only chat needs a Codex account")
        try:
            cwd = ensure_research_cwd()
        except OSError as exc:
            raise HTTPException(
                status_code=422, detail=f"could not make the research folder: {exc}"
            ) from None
    else:
        try:
            cwd = Path(body.cwd).expanduser().resolve()
        except (OSError, RuntimeError):
            raise HTTPException(status_code=422, detail="invalid working directory") from None
    undeliverable = provider.user_message_refusal(body.message)
    if undeliverable is not None:
        # A brief the delegate's CLI would swallow starts a chat that answers a
        # task it never read, and the parent has no way to tell.
        raise HTTPException(status_code=422, detail=undeliverable)
    parent_session = _delegation_parent_session(request, body)
    message = body.message
    if body.sandbox == "read-only" and account.provider_id == "codex" and not web_only:
        # Not for a web-only chat: its question may come from anyone (#4381).
        # Claude's read-only mapping (plan mode) keeps its network, so only a Codex
        # delegate needs the referenced text handed over (#787). The caller's message is
        # validated at its own length: the prepended context is trimmed to what fits
        # rather than turning a previously-valid delegation into a refusal.
        context = await _read_only_delegation_context(request, parent_session)
        if context:
            limit = get_injector(request).config.max_message_chars
            room = len(context) if limit is None else limit - len(message) - 2
            if len(context) > room:
                context = context[: max(room - 22, 0)].rstrip()
                context = f"{context}\n\n(context truncated)" if context else ""
            if context:
                message = f"{context}\n\n{message}"
    result, delegation_id = await get_injector(request).start_delegation(
        account,
        provider,
        cwd,
        message,
        sandbox="read-only" if web_only else body.sandbox,
        model=body.model,
        effort=body.effort,
        approval_policy="never" if web_only else body.approval_policy,
        parent_session_id=parent_session,
        web_only=web_only,
    )
    if not result.accepted or delegation_id is None:
        raise HTTPException(status_code=422, detail=result.reason)
    return {
        "id": delegation_id,
        "state": "starting",
        "status_url": f"/api/delegations/{delegation_id}",
        "timeout_s": get_injector(request).config.delegation_timeout_s,
        # What was actually recorded as the parent, so a caller that named one
        # can tell that it did not stick instead of discovering that its work
        # did not roll up later. Null means this child stays top-level in session
        # history, while the delegated marker still keeps it out of Deckhand.
        "parent_session": parent_session,
    }


@router.get("/delegations/{delegation_id}")
async def delegation_status(request: Request, delegation_id: str) -> dict:
    status = get_injector(request).delegation_status(delegation_id)
    if status is None:
        raise HTTPException(status_code=404, detail="unknown delegation")

    state = status.state
    interaction = None
    session_url = None
    if status.session_key is not None:
        session_url = get_state(request).chat_path_for_session(status.session_key)
        session = get_state(request).sessions.get(status.session_key)
        if session is not None:
            interaction = pending_interaction_for(session, get_accounts(request))
            if interaction is not None and state == "running":
                state = "waiting"

    return {
        "id": status.id,
        "state": state,
        "account_key": status.account_key,
        "session_key": status.session_key,
        "session_url": session_url,
        "reason": status.reason,
        "final_message": status.final_message,
        "interaction": _interaction_payload(interaction),
    }


class HeavySlotRequest(BaseModel):
    """An ask for one of the host's heavy slots.

    Every field is optional: a caller that wants a slot on the default terms
    posts an empty body.
    """

    label: str = ""
    ttl_s: float | None = None
    wait_s: float = 0.0


@router.post("/heavy-slots")
async def acquire_heavy_slot(request: Request, body: HeavySlotRequest) -> dict:
    """Take a host-wide heavy slot, so this caller's heavy work waits its turn.

    For clients the deck did not spawn — a systemd service, a cron script, any
    process with no shim on its PATH and no ``PreToolUse`` hook — which is the
    only kind the command classifier cannot reach. The caller runs its own work
    and releases the lease afterwards; the deck never learns what ran.

    Answers 503 when every slot is busy, which is an ordinary answer and not a
    fault: back off and ask again, or pass ``wait_s`` to have the deck hold the
    request open for you.

    The lease **expires** unless heartbeated. A ``flock`` dies with the process
    holding it, so a killed run cannot strand a slot; an HTTP caller that
    vanishes can, and this host has one heavy slot to strand.
    """
    return await _runtime_proxy(request, "POST", "/heavy-slots", json=body.model_dump())


@router.get("/heavy-slots")
async def list_heavy_slots(request: Request) -> dict:
    """What is holding a heavy slot right now, and how many there are."""
    return await _runtime_proxy(request, "GET", "/heavy-slots")


@router.post("/heavy-slots/{lease_id}/heartbeat")
async def heartbeat_heavy_slot(request: Request, lease_id: str) -> dict:
    """Keep a lease alive. 404 once it is not held — expired, released, or the
    runtime restarted underneath it — so a caller can tell "still mine" from
    "someone else may be running now" and stop rather than carry on regardless.
    """
    return await _runtime_proxy(request, "POST", f"/heavy-slots/{lease_id}/heartbeat")


@router.delete("/heavy-slots/{lease_id}")
async def release_heavy_slot(request: Request, lease_id: str) -> dict:
    """Give the slot back. Releasing one that is already gone is not an error."""
    return await _runtime_proxy(request, "DELETE", f"/heavy-slots/{lease_id}")


class BrowserErrorReport(BaseModel):
    """One uncaught failure a page forwarded back to the deck.

    Everything is optional because a browser gives different shapes for a thrown
    error, a rejected promise, and a cross-origin script it refuses to describe.
    Field lengths are bounded when the report is recorded, not here, so a report
    that is too long is still recorded rather than rejected outright.
    """

    kind: str = "error"
    message: str = ""
    source: str = ""
    line: int | None = None
    column: int | None = None
    stack: str = ""
    page: str = ""


@router.post("/browser-errors", status_code=204)
async def report_browser_error(request: Request, body: BrowserErrorReport) -> Response:
    """Record an uncaught browser failure in the server's log (#1514).

    Without this the page is the one part of the deck whose failures leave no
    trace on the host at all: they land in a console nobody has open, usually on
    a phone. Recording is deliberately unconditional — the journal line is worth
    having whether or not external reporting is configured.
    """

    error_reporting.record_browser_error(
        kind=body.kind,
        message=body.message,
        source=body.source,
        line=body.line,
        column=body.column,
        stack=body.stack,
        page=body.page,
        user_agent=request.headers.get("user-agent", ""),
    )
    return Response(status_code=204)
