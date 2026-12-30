"""Full-page routes."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from .. import (
    chat_read,
    github_silence,
    github_suspension,
    live_prototype,
)
from ..chat_transcript import chat_event_id
from ..core.records import HANDING_OVER, READ, TAKEN, WAITING
from ..providers import PROVIDERS
from ..providers.base import SessionProvider
from ..usage_week_chart import WEEK, ZEROED_LOOKBACK, week_chart, week_start
from .account_settings import choice_label, effective_new_session_defaults
from .chat.page import chat_page
from .deps import (
    get_accounts,
    get_db,
    get_state,
    get_templates,
    require_access,
    resolve_session,
)
from .render import (
    all_accounts_chart,
)
from .routes_actions import (
    _require_same_origin,
    starting_chat_context,
)
from .routes_works import new_work_form

router = APIRouter()

#: A turn or a range of turns: 7, 3-7 or 5-. Nine digits so ``int`` cannot refuse it.
_TURNS_RE = re.compile(r"(?P<first>\d{1,9})(?:(?P<open>-)(?P<last>\d{0,9}))?")
logger = logging.getLogger(__name__)
STOP_ANSWER_S = 100.0  # the runtime has 90 s to stop a container


def _show_new_chat_cwd_option(cwd: Path) -> bool:
    """Keep history shallow and omit linked Git worktrees."""
    try:
        resolved_cwd = cwd.expanduser().resolve()
        git_marker = resolved_cwd / ".git"
        if git_marker.is_file():
            return False
        relative_cwd = resolved_cwd.relative_to(Path.home().resolve())
    except (OSError, RuntimeError, ValueError):
        # Paths outside home, or paths that cannot otherwise be inspected safely,
        # retain the historical behavior instead of disappearing from the picker.
        return True
    if len(relative_cwd.parts) <= 1:
        return True
    return git_marker.is_dir()


async def _shown_new_chat_cwds(cwds: Iterable[str]) -> set[str]:
    """Which of these directories the New-chat picker may offer.

    Each directory is checked once per web process, away from the event loop: checking them
    all again there whenever one new chat directory appeared held every open page for up to
    4.5 s (#6753). Whether a directory is a checkout or a linked worktree does not change
    while it is in use, so an answer stands until the next web start.
    """
    wanted = set(cwds)
    if unchecked := wanted - _cwd_shown.keys():
        _cwd_shown.update(
            await asyncio.to_thread(
                lambda: {cwd: _show_new_chat_cwd_option(Path(cwd)) for cwd in unchecked}
            )
        )
    return {cwd for cwd in wanted if _cwd_shown[cwd]}


# Every directory ``_shown_new_chat_cwds`` has checked, and its answer.
_cwd_shown: dict[str, bool] = {}


def _new_chat_accounts(accounts) -> list:
    return [
        account
        for account in accounts
        if PROVIDERS[account.provider_id].offers_new_session(account)
    ]


async def _new_chat_cwd_options(state, account_keys: set[str]) -> list[str]:
    """Directories the New-chat picker offers: the chats' own, each named once (#766)."""
    return sorted(
        await _shown_new_chat_cwds(
            str(session.cwd)
            for session in state.all_sessions()
            if session.account_key in account_keys and session.cwd is not None
        )
    )


async def check_new_chat_cwds(accounts, state) -> None:
    """Check the chats' directories after a start, before a page needs them (#6753)."""
    await _new_chat_cwd_options(
        state, {account.key for account in _new_chat_accounts(accounts)}
    )


def _advanced_summary(defaults: dict[str, str]) -> str:
    """The read-only line above the new-chat form's collapsed advanced block.

    ``choice_label`` answers with the sentinel ``"account"`` when the deck holds no
    explicit default, which reads as nonsense twice in one line — "account ·
    account" tells a reader nothing about what the chat will actually use (#1912).
    """
    parts = [part for part in (defaults["model"], defaults["effort"]) if part]
    if parts and all(part == "account" for part in parts):
        return "Account defaults"
    return " · ".join(
        "account default" if part == "account" else part for part in parts
    )


async def _session_list_controls_context(
    request: Request, accounts, state, *, include_cwd_options: bool = True
) -> dict[str, object]:
    """Build the controls that accompany every full session list.

    ``include_cwd_options`` is False for a render that does not mount the session
    list — the in-page chat open, whose response is only ``.session-detail``. The
    directory picker lives in ``partials/session_list_controls.html`` alone, so
    scanning the deck's directories for it there is pure latency on the one
    action this page exists to make fast (#766).
    """
    new_chat_accounts = _new_chat_accounts(accounts)
    new_chat_account_keys = {account.key for account in new_chat_accounts}
    # Model options for each provider present in the create form; the picker JS
    # shows only those matching the selected account's provider.
    new_chat_models = [
        {"provider_id": provider_id, "value": choice.value, "label": choice.label}
        for provider_id in sorted({account.provider_id for account in new_chat_accounts})
        for choice in PROVIDERS[provider_id].selectable_models
    ]
    new_chat_efforts = [
        {"provider_id": provider_id, "value": choice.value, "label": choice.label}
        for provider_id in sorted({account.provider_id for account in new_chat_accounts})
        for choice in PROVIDERS[provider_id].selectable_efforts
    ]
    initial_provider_id = (
        new_chat_accounts[0].provider_id if new_chat_accounts else None
    )
    # The same meters the sticky usage header reads, so the account buttons and the
    # header can never disagree about what an account has left (#1912). Rendered
    # with the page and never refreshed in place: this control holds a selection.
    from .render import _usage_rows

    new_chat_usage = {
        row["account"].key: row
        for row in _usage_rows(
            new_chat_accounts, state, getattr(request.app.state, "auth_watch", None)
        )
    }
    new_chat_defaults = {}
    for account in new_chat_accounts:
        provider = PROVIDERS[account.provider_id]
        defaults = effective_new_session_defaults(request, account, provider)

        new_chat_defaults[account.key] = {
            "model": choice_label(defaults.model, provider.selectable_models),
            "effort": choice_label(defaults.effort, provider.selectable_efforts),
        }
    cwd_options: list[str] = []
    default_cwd = ""
    if include_cwd_options:
        cwd_options = await _new_chat_cwd_options(state, new_chat_account_keys)
        manual_cwd = get_db(request).load_manual_new_chat_cwd()
        # Membership first: an entry already in the list has been checked, and
        # re-resolving it is another round of filesystem work for nothing.
        if (
            manual_cwd
            and manual_cwd not in cwd_options
            and await _shown_new_chat_cwds([manual_cwd])
        ):
            cwd_options.insert(0, manual_cwd)
        # A configured default always wins over the remembered last-used cwd.
        configured_default = request.app.state.config.inject.new_chat_default_cwd
        default_cwd = (
            configured_default or manual_cwd or (cwd_options[0] if cwd_options else "")
        )
        if (
            default_cwd
            and default_cwd not in cwd_options
            and await _shown_new_chat_cwds([default_cwd])
        ):
            cwd_options.insert(0, default_cwd)

    return {
        "new_chat_accounts": new_chat_accounts,
        "new_chat_enabled": request.app.state.config.inject.enabled,
        "new_chat_cwds": cwd_options,
        "new_chat_default_cwd": default_cwd,
        "new_chat_models": new_chat_models,
        "new_chat_efforts": new_chat_efforts,
        # Match the first selected account before model_picker.js hydrates. A
        # deferred picker can arrive after first paint on a slow connection;
        # hiding these fields until then moved the whole session transcript.
        "new_chat_initial_has_models": any(
            model["provider_id"] == initial_provider_id for model in new_chat_models
        ),
        "new_chat_initial_has_efforts": any(
            effort["provider_id"] == initial_provider_id
            for effort in new_chat_efforts
        ),
        "new_chat_defaults": new_chat_defaults,
        "new_chat_usage": new_chat_usage,
        "new_chat_advanced_summary": (
            _advanced_summary(new_chat_defaults[new_chat_accounts[0].key])
            if new_chat_accounts
            else ""
        ),
    }


def _github_health() -> dict[str, object]:
    suspended = github_suspension.suspensions()
    return {
        "state": "suspended" if suspended else "ok",
        "suspended": [item.as_dict() for item in suspended],
        "silent": [item.repository for item in github_silence.silences()],
    }


def _services_health(request: Request) -> dict[str, object]:
    follower = getattr(request.app.state, "services_follower", None)
    if follower is None:
        return {"state": "in_web"}
    if not follower.enabled:
        return {"state": "off"}
    down = follower.unreachable()
    return {"state": "unreachable", **down} if down else {"state": "ok"}


@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    state = get_state(request)
    return JSONResponse(
        {
            "status": "ok",
            "accounts": len(get_accounts(request)),
            "sessions": len(state.sessions),
            "revision": getattr(request.app.state, "revision", None),
            # Not folded into `status`: the web process is up, and the deploy script
            # reads `status` as exactly that. This says whether GitHub still lets the
            # deck speak (#2682).
            "github": _github_health(),
            # Whether the Work services process answers on its socket (#4454): without it no
            # Work is routed, nothing merges and the backstop does not run.
            "services": _services_health(request),
        }
    )


@router.get("/settings", response_class=HTMLResponse, dependencies=[Depends(require_access)])
async def settings_page(request: Request) -> HTMLResponse:
    """Deck-wide settings; anything account-scoped stays on /accounts/{key}."""
    from .settings_page import settings_context

    return get_templates(request).TemplateResponse(
        request, "settings.html", settings_context(request)
    )


@router.get("/android/agentdeck.apk", dependencies=[Depends(require_access)])
async def android_app_download(request: Request) -> Response:
    """The newest Android app build (#4908), which Settings links.

    Only the file `latest.json` names in the build folder is ever served; the
    signing key lives in another folder and is never reachable from here.
    """
    from fastapi.responses import FileResponse

    from ..android_apk import APK_MEDIA_TYPE, latest_build

    build = latest_build()
    if build is None:
        return Response("No Android app has been built on this deck yet.", status_code=404)
    return FileResponse(
        build.path,
        media_type=APK_MEDIA_TYPE,
        filename=build.download_name,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/android/latest", dependencies=[Depends(require_access)])
async def android_app_latest(request: Request) -> JSONResponse:
    """The newest app build's version, for android_update.js to compare with the app's (#6184)."""
    from ..android_apk import latest_build

    build = latest_build()
    return JSONResponse(
        {
            "version_code": build.version_code if build else 0,
            "tells_version": bool(build and build.tells_version),
        },
        headers={"Cache-Control": "no-store"},
    )


def _process_chats(request: Request) -> dict:
    from ..host_processes import ChatOwner

    return {
        session.pid: ChatOwner(session.key, session.display_title, session.proc_start)
        for session in get_state(request).all_sessions()
        if session.pid
    }


async def _process_context(request: Request) -> dict:
    """Two /proc reads two seconds apart, off the event loop (#2663)."""
    from ..host_processes import sample_processes

    snapshot = await asyncio.to_thread(sample_processes, _process_chats(request))
    state = get_state(request)
    return {
        "snapshot": snapshot,
        "host": state.host_stats,
        "containers": getattr(state, "container_report", None),
        **_containers_context(request),
    }


def _utcnow():
    from datetime import UTC, datetime

    return datetime.now(UTC)


def _containers_context(request: Request, notice: str = "") -> dict:
    """The containers section (#4884): the last sweep, and the chats' titles it names."""
    from datetime import UTC, datetime

    state = get_state(request)
    return {
        "report": getattr(state, "container_report", None),
        "now": datetime.now(UTC),
        "titles": {session.key: session.display_title for session in state.all_sessions()},
        "chat_path": state.chat_path_for_session,
        "notice": notice,
    }


@router.post(
    "/processes/containers/{container_id}/stop",
    response_class=HTMLResponse,
    dependencies=[Depends(require_access)],
)
async def stop_container(request: Request, container_id: str, view: str = "") -> HTMLResponse:
    """A person's Stop on an unowned container; checked again before anything stops.

    ``view=front`` answers with the front page's folded list, else /processes' section."""
    _require_same_origin(request)
    sweep = getattr(request.app.state, "container_sweep", None)
    if sweep is None or not re.fullmatch(r"[0-9a-f]{12,64}", container_id):
        answer = {"stopped": False, "reason": "no such container"}
    elif (copy := getattr(request.app.state, "page_copy", None)) is not None:
        # The background program sweeps (#6911). No answer is a 503, "Not confirmed".
        answer = await copy.ask("stop_container", container_id, wait=STOP_ANSWER_S)
    else:
        answer = await sweep.stop_unowned(container_id)
    notice = (
        f"Stopped {answer.get('name') or container_id[:12]}."
        if answer.get("stopped")
        else f"Not stopped: {answer.get('reason') or 'unknown'}."
    )
    template = "partials/containers_front.html" if view == "front" else "partials/containers.html"
    return get_templates(request).TemplateResponse(
        request, template, _containers_context(request, notice)
    )


@router.get("/processes", response_class=HTMLResponse, dependencies=[Depends(require_access)])
async def processes_page(request: Request) -> HTMLResponse:
    """Who is using this host's CPU now. Measured only when opened or refreshed."""
    response = get_templates(request).TemplateResponse(
        request, "processes.html", await _process_context(request)
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get(
    "/partials/processes", response_class=HTMLResponse, dependencies=[Depends(require_access)]
)
async def processes_partial(request: Request) -> HTMLResponse:
    response = get_templates(request).TemplateResponse(
        request, "partials/process_tables.html", await _process_context(request)
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/pollers", response_class=HTMLResponse, dependencies=[Depends(require_access)])
async def pollers(request: Request) -> HTMLResponse:
    """The operator surface for this host's Poller Instances (#182).

    Everything shown is read from durable files and systemd, never from a live channel, so the
    page is honest about instances that are not running: an overdue instance reads as stale rather
    than as current.
    """
    from .. import project_source
    from .render import poller_context

    templates = get_templates(request)
    boards = await request.app.state.issues.resolve_instance_boards()
    shared_changes = await project_source.changed_sources(
        getattr(getattr(request.app.state.config, "poller", None), "root", project_source.ROOT)
    )
    request.app.state.poller_shared_changes = shared_changes
    return templates.TemplateResponse(
        request,
        "pollers.html",
        poller_context(request, boards=boards, shared_changes=shared_changes),
    )


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_access)])
async def dashboard(request: Request) -> Response:
    """The Work-first front page (#2219): Works in sections, the board in a line, and what no
    Work owns. No chat list; the chats outside every Work are at ``/chats`` (#2256)."""
    if request.query_params.get("chats") == "1":
        # `/?chats=1` opened the old deck's chat list (#1498): a stale link or history entry
        # lands on the chats view, never on the old deck (#2256).
        return RedirectResponse("/chats", status_code=307)
    from .work_view import (
        StepTimes,
        chats_front,
        chats_starred,
        render_chat_rows,
        render_chats_more,
        row_renders,
    )

    times = StepTimes(getattr(request.state, "received_at", None))
    templates = get_templates(request)
    accounts = get_accounts(request)
    state = get_state(request)
    from .render import _usage_rows
    from .routes_helpers import render_row
    from .standin import render_card

    # The snapshot is the refresher's, so a page load costs no Run-trace reads unless nothing
    # has been built yet or it is stale — and nothing here builds the chat list or its
    # presentation. A stale one gets a short moment to rebuild, so a quick
    # rebuild is drawn at once (#3108); a slower one swaps the cards when it lands (#4639).
    work_overview = await request.app.state.work_overview.front_page(wait=FRESH_WAIT_S)
    times.lap("overview")
    rows = _usage_rows(accounts, state, request.app.state.auth_watch)
    new_work = new_work_form(request)
    times.lap("forms")
    controls = await _session_list_controls_context(request, accounts, state)
    times.lap("controls")
    # The rows its stream sends, from one shared render per revision (#3228).
    renders = row_renders(request.app.state)
    chats = chats_front(request.app, work_overview)
    resp = templates.TemplateResponse(
        request,
        "chats_front.html",
        {
            "work_overview": work_overview,
            "chat_list": render_chat_rows(templates, chats, "list", renders=renders),
            "chat_stars": render_chat_rows(
                templates, chats_starred(work_overview), "starred", renders=renders
            ),
            "chat_more": render_chats_more(templates, work_overview) if work_overview else "",
            "standin_card": render_card(request, work_overview),
            "helpers_row": render_row(request),
            "messages_tab": bool(request.app.state.config.messages.socket),
            "rows": rows,
            "host": state.host_stats,
            "containers": getattr(state, "container_report", None),
            "containers_now": _utcnow(),
            "new_work": new_work,
            **controls,
        },
    )
    times.lap("render")
    # Live dashboard — always revalidate so a deploy's HTML (and the inline
    # SSE-recovery JS) reaches the phone instead of a stale browser-cached copy.
    resp.headers["Cache-Control"] = "no-cache"
    _note_slow_page(resp, "front page", "/", times)
    return resp


# How long the front page waits for a missing or stale Work overview (#3108). A rebuild was
# 0.3-0.5 s on the settled live deck, and over 2 s when it was busy; one slower than this is
# pushed to the page when it lands. The owner chose an open that is always fast over never
# seeing the old cards for a moment (#4639).
FRESH_WAIT_S = 0.3

# A page open slower than this logs its steps, as the Work page's does (#2654, #2841).
SLOW_PAGE_MS = 1000.0


def _note_slow_page(resp: Response, page: str, what: str, times, *, header: bool = True) -> None:
    """Give a page its ``Server-Timing`` header, and log its steps when it was slow (#2841).

    ``lag`` is the time the request waited for the event loop before the handler ran.
    ``header`` is False where ``action_timing`` already writes the header for the request.
    """
    if header:
        resp.headers["Server-Timing"] = times.server_timing()
    if times.total_ms > SLOW_PAGE_MS:
        logger.warning("slow %s %s total=%.0fms %s", page, what, times.total_ms, times.summary())


@router.get(
    "/chats",
    response_class=HTMLResponse,
    dependencies=[Depends(require_access)],
)
async def chats_page(request: Request) -> HTMLResponse:
    """The chats no Work owns (#2256): the board strip and the chat list.

    The list is rendered once, here, and filtered by this page's own address (#2603): it
    stopped being the front page, so it no longer streams or filters in the browser. An
    old ``?chats=1`` is simply ignored. A Work's chats are left out; they are reached from
    the Work.
    """
    templates = get_templates(request)
    accounts = get_accounts(request)
    state = get_state(request)
    from ..guess import guessing_enabled
    from .render import (
        ChatListQuery,
        _usage_rows,
        board_strip_context,
        render_session_groups,
        session_list_context,
    )
    from .work_view import work_chat_ids

    presentation = state.session_presentation()
    session_context = session_list_context(
        accounts,
        presentation,
        injector=request.app.state.injector,
        assistant=request.app.state.assistant,
        query=ChatListQuery.from_params(request.query_params),
        work_chat_ids=work_chat_ids(request.app),
    )
    session_context["rendered_groups"] = render_session_groups(templates, session_context)
    resp = templates.TemplateResponse(
        request,
        "chats.html",
        {
            # The filters are remembered only while "Guess for me" is on (#3367).
            "remember_filters": guessing_enabled(request.app),
            "rows": _usage_rows(accounts, state, request.app.state.auth_watch),
            "host": state.host_stats,
            "containers": getattr(state, "container_report", None),
            **session_context,
            **await _session_list_controls_context(request, accounts, state),
            **board_strip_context(request, state),
        },
    )
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@router.get(
    "/accounts",
    response_class=HTMLResponse,
    dependencies=[Depends(require_access)],
)
async def accounts_page(request: Request) -> HTMLResponse:
    from .render import _usage_rows

    accounts = get_accounts(request)
    rows = _usage_rows(accounts, get_state(request), request.app.state.auth_watch)
    account_rows = []
    for row in rows:
        account = row["account"]
        provider = PROVIDERS[account.provider_id]
        defaults = effective_new_session_defaults(request, account, provider)
        account_rows.append(
            {
                **row,
                "default_model": choice_label(
                    defaults.model, provider.selectable_models
                ),
                "default_effort": choice_label(
                    defaults.effort, provider.selectable_efforts
                ),
            }
        )
    # Every account's week meter summed by hour (#5167; Codex too since #5410, the
    # owner's ask): their weeks reset at different times, so this is the last 7 days.
    # An account with no week reading drops out of the sum by itself.
    week_chart = _week_chart_view(request, [a.key for a in accounts], None, summed=True)
    return get_templates(request).TemplateResponse(
        request, "accounts.html", {"account_rows": account_rows, "week_chart": week_chart}
    )


# How far back a typed ``?week=N`` may reach with no reading that old: an empty
# week, not an error. Earlier itself stops at the oldest stored reading.
MIN_WEEKS_BACK = 52


def _account_week_chart(request: Request, account_key: str, snap) -> dict | None:
    """A week's usage hour by hour (#5167): ``?week=N`` steps N week windows back
    from the current one. ``None`` when there is nothing to draw."""
    return _week_chart_view(request, [account_key], snap.seven_day_resets_at if snap else None)


def _week_chart_view(
    request: Request, account_keys: list[str], resets_at, *, summed: bool = False
) -> dict | None:
    """The hour-by-hour week chart for one account, or several summed (#5167):
    ``?week=N`` steps N week windows back. ``None`` with no reading to draw."""
    db = get_db(request)
    oldest_each = [db.oldest_week_usage(key) for key in account_keys]
    keys = [key for key, at in zip(account_keys, oldest_each, strict=True) if at is not None]
    if not keys:
        return None
    oldest = min(at for at in oldest_each if at is not None)
    now = datetime.now(UTC)
    start, known = week_start(resets_at, now)
    # The window that holds the oldest reading, however long history is kept.
    limit = max(MIN_WEEKS_BACK, -((oldest - start) // WEEK))
    try:
        back = min(max(int(request.query_params.get("week", "0")), 0), limit)
    except ValueError:
        back = 0
    start -= back * WEEK
    end = min(now, start + WEEK)
    if summed:
        chart = all_accounts_chart(db, get_state(request), keys, start, end)
    else:
        chart = week_chart(
            db.week_usage_since(keys[0], start, end),
            start,
            end,
            known_start=known,
            reset=resets_at,
            zeroed=db.week_usage_zeroed(keys[0], start - ZEROED_LOOKBACK),
            today=now,
        )
    return {
        "chart": chart,
        "back": back,
        "earlier": oldest < start,
        "summed": summed,
    }


@router.get(
    "/accounts/{account_key}",
    response_class=HTMLResponse,
    dependencies=[Depends(require_access)],
)
async def account_page(request: Request, account_key: str) -> HTMLResponse:
    from .account_settings import account_settings_context
    from .render import _usage_rows

    account = next(
        (item for item in get_accounts(request) if item.key == account_key), None
    )
    if account is None:
        raise HTTPException(status_code=404, detail="unknown account")
    provider = PROVIDERS[account.provider_id]
    row = _usage_rows(
        [account], get_state(request), request.app.state.auth_watch
    )[0]
    return get_templates(request).TemplateResponse(
        request,
        "account.html",
        {
            **account_settings_context(request, account, provider),
            "row": row,
            "week_chart": _account_week_chart(request, account.key, row["usage"]),
            "planned_reset_at": get_db(request).planned_resets().get(account.key),
            "auth": request.app.state.auth_watch.status(account.key),
            "auth_flow": request.app.state.auth_watch.flow(account.key),
        },
    )


@router.get(
    "/chats/{chat_id}/transcript.json",
    response_class=JSONResponse,
    dependencies=[Depends(require_access)],
    name="chat_transcript",
)
async def chat_transcript(request: Request, chat_id: str) -> JSONResponse:
    """The chat URL's transcript, so ``<session_url>/transcript.json`` works.

    A published chat URL is the one a worker hands on to whoever continues its
    card, and the reader appends this path to it. Without this route the
    canonical URL would be the one form of the link that could not be read.
    """
    state = get_state(request)
    chat = state.chat_by_id(chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="unknown chat")
    session = state.current_session_for_chat(chat)
    if session is None:
        raise HTTPException(status_code=404, detail="chat has no available session")
    from ..models import Capability

    accounts_by_key = {account.key: account for account in get_accounts(request)}
    encoded_events = []
    readable_leg_found = False
    for leg_index, session_key in enumerate(state.chat_session_keys(session.key)):
        leg_session = state.sessions.get(session_key)
        if leg_session is None:
            continue
        account = accounts_by_key.get(leg_session.account_key)
        if account is None or Capability.TRANSCRIPT not in leg_session.capabilities:
            continue
        readable_leg_found = True
        encoded_events.extend(
            await _encoded_transcript_events(
                request,
                account,
                leg_session,
                PROVIDERS[account.provider_id],
                leg_index=leg_index,
            )
        )
    if not readable_leg_found:
        raise HTTPException(status_code=404, detail="transcript unavailable")
    return _transcript_response(request, session, encoded_events)


async def _encoded_transcript_events(
    request: Request,
    account,
    session,
    provider: SessionProvider,
    *,
    leg_index: int,
) -> list[dict]:
    """Serialize one concrete leg while keeping its native action targets."""
    events = await provider.read_transcript(account, session)
    encoded_events = []
    for event in events:
        encoded = jsonable_encoder(event)
        # ``seq`` stays native to this leg because that is what the provider
        # takes; the chat identity is what an anchor or a link needs.
        encoded["chat_event_id"] = chat_event_id(leg_index, event.seq)
        encoded["image_urls"] = [
            str(
                request.url_for(
                    "transcript_image",
                    session_key=session.key,
                    seq=event.seq,
                    image_index=index,
                )
            )
            for index in range(len(event.image_media_types))
        ]
        encoded_events.append(encoded)
    return encoded_events


def _transcript_response(
    request: Request, session, encoded_events: list[dict]
) -> JSONResponse:
    response = JSONResponse(
        {
            "session_key": session.key,
            "account_key": session.account_key,
            "working_directory": str(session.cwd) if session.cwd else None,
            "session_url": str(
                request.url_for("chat_detail", chat_id=session.chat_id)
                if session.chat_id
                else request.url_for("session_detail", session_key=session.key)
            ),
            "events": encoded_events,
        }
    )
    response.headers["Cache-Control"] = "no-cache"
    return response


@router.get(
    "/sessions/{session_key}/transcript.json",
    response_class=JSONResponse,
    dependencies=[Depends(require_access)],
)
async def session_transcript(request: Request, session_key: str) -> JSONResponse:
    """Expose the complete normalized transcript for agent-to-agent handoffs."""
    account, session, provider = resolve_session(request, session_key)
    from ..models import Capability

    if Capability.TRANSCRIPT not in session.capabilities:
        raise HTTPException(status_code=404, detail="transcript unavailable")
    state = get_state(request)
    chat_keys = state.chat_session_keys(session.key)
    leg_index = chat_keys.index(session.key) if session.key in chat_keys else 0
    encoded_events = await _encoded_transcript_events(
        request, account, session, provider, leg_index=leg_index
    )
    return _transcript_response(request, session, encoded_events)


@router.get(
    "/api/sessions/{session_key}/history",
    response_class=PlainTextResponse,
    dependencies=[Depends(require_access)],
)
async def session_history(
    request: Request,
    session_key: str,
    outline: bool = False,
    turns: str = "",
    last: int | None = None,
    search: str = "",
    role: str = "",
    tools: str = chat_read.TOOLS_NONE,
    after: str = "",
    event: str = "",
    offset: int = 0,
    page_chars: int = chat_read.PAGE_CHARS,
) -> PlainTextResponse:
    """A chat read in parts, as plain text, without waking it (#4169).

    ``transcript.json`` hands over everything; an agent picking up from an old chat wants
    a small part, and pays for every character it reads. ``agentdeck chat-read`` calls this.
    """
    _account, session, _provider = resolve_session(request, session_key)
    match = _TURNS_RE.fullmatch(turns)
    roles = tuple(item for item in role.split(",") if item) or chat_read.DEFAULT_ROLES
    # Name each wrong option the way `agentdeck chat-read` spells it, with what it
    # takes, so an agent reading in parts can fix its call (#4179).
    problems = []
    if turns and match is None:
        problems.append(f"--turns {turns[:40]!r}: give a turn or range, such as 7, 3-7 or 5-")
    if last is not None and last < 1:
        problems.append(f"--last {last}: give 1 or more")
    if not set(roles) <= set(chat_read.ROLES):
        problems.append(
            f"--role {role[:40]!r}: give one or more of {','.join(chat_read.ROLES)},"
            " separated by commas"
        )
    if tools not in chat_read.TOOL_LEVELS:
        problems.append(f"--tools {tools[:40]!r}: give one of {', '.join(chat_read.TOOL_LEVELS)}")
    if offset < 0:
        problems.append(f"--offset {offset}: give 0 or more")
    if not chat_read.MIN_PAGE_CHARS <= page_chars <= chat_read.MAX_PAGE_CHARS:
        problems.append(
            f"--page-chars {page_chars}: give {chat_read.MIN_PAGE_CHARS:,}"
            f" to {chat_read.MAX_PAGE_CHARS:,}"
        )
    if problems:
        raise HTTPException(status_code=422, detail="bad filter: " + "; ".join(problems))
    state = get_state(request)
    lines = await chat_read.load_lines(
        session.key,
        leg_keys=state.chat_session_keys(session.key),
        sessions=state.sessions,
        accounts_by_key={account.key: account for account in get_accounts(request)},
        providers=PROVIDERS,
    )
    if lines is None:
        raise HTTPException(status_code=404, detail="transcript unavailable")
    if event:
        text = chat_read.one_event(lines, session.key, event, offset, page_chars)
        if text is None:
            raise HTTPException(status_code=404, detail="no such event in this chat")
        return PlainTextResponse(text)
    first = int(match["first"]) if match else None
    final = int(match["last"]) if match and match["last"] else first
    query = chat_read.Query(
        first_turn=first,
        last_turn=None if match and match["open"] and not match["last"] else final,
        last=last,
        search=search,
        roles=roles,
        tools=tools,
        after=after,
        page_chars=page_chars,
    )
    reader = chat_read.outline if outline else chat_read.read
    return PlainTextResponse(reader(lines, session.key, query))


def _cold_chat(
    request: Request, account, session, provider, *, interaction_open: bool | None = None
):
    """Whether this chat page asks before a message wakes the chat (#4169)."""
    from datetime import UTC, datetime

    from ..cold_chat import cold_chat
    from ..models import Capability
    from .render import pending_injection_messages

    injector = request.app.state.injector
    can_continue = (
        request.app.state.config.inject.enabled
        and Capability.TRANSCRIPT in session.capabilities
        and session.cwd is not None
        and PROVIDERS[account.provider_id].offers_new_session(account)
    )
    if interaction_open is None:
        interaction_open = (
            can_continue and provider.pending_interaction(account, session) is not None
        )
    return cold_chat(
        get_state(request).session_presentation().display(session),
        now=datetime.now(UTC),
        # A message already waiting wakes it whatever the answer.
        busy=injector.session_busy(session.key)
        or bool(pending_injection_messages(injector.status(session.key))),
        question_open=bool(session.question) or interaction_open,
        can_continue=can_continue,
    )


@router.get(
    "/sessions/starting/{token}",
    dependencies=[Depends(require_access)],
)
async def starting_chat(request: Request, token: str) -> RedirectResponse:
    """Send a start's stable link to whatever it has become (#1799).

    This used to be a waiting page you landed on the moment you pressed Start. Nothing
    presses through to it now — a start runs in the background and its chat arrives in
    the chat list on its own — but the link itself outlives the page: a Continue handoff
    writes it into a message for a person to click later, and the machine callbacks
    answer with it. So it forwards to the chat once the token names one. A start still under
    way is waited for a little first (#5891): a New work receipt links here
    about two seconds before the chat is named. One that never binds lands on
    the chat list, where a chat that is running would be visible anyway.
    """
    from .routes_works import WORK_CHAT_POLL_S, WORK_CHAT_WAIT_S

    loop = asyncio.get_running_loop()
    deadline = loop.time() + WORK_CHAT_WAIT_S
    while True:
        context = await starting_chat_context(request, token)
        if context["session_key"]:
            destination = context["chat_url"] or f"/sessions/{context['session_key']}"
            if request.query_params.get("pane") == "extra" and "?" not in destination:
                destination += "?pane=extra"
            return RedirectResponse(destination, status_code=303)
        under_way, fallback = _start_under_way(request, token, context)
        if not under_way or loop.time() >= deadline:
            return RedirectResponse(fallback, status_code=303)
        await asyncio.sleep(WORK_CHAT_POLL_S)


def _start_under_way(request: Request, token: str, context: dict) -> tuple[bool, str]:
    """Whether a start with no chat yet may still name one, and where its link goes if not.

    A link pressed in the seconds before the provider names the chat used to land on the chat
    list (#5891): so it waits, as ``/works/<id>/chat`` does, while this process's own start is
    still starting, or while a New work press's early start (``wc-new:<press>``, #5868) may
    still bind. A New work press whose issue is known falls back to its Work's chat, which is
    the Controller's own agent when the early one did not start; anything else to the chat
    list.
    """
    from ..work_controller import policy as p
    from ..work_overview import work_href
    from . import new_work_start
    from .routes_controller import controller_store

    under_way = context["starting_state"] == "starting"
    prefix = new_work_start.token_of("")
    if not token.startswith(prefix):
        # The new chat page starts its chats in the core, which alone knows of them until then.
        door = request.app.state.chat_pages.door
        start = door.send_of(token) if door and not under_way else None
        going_on = (WAITING, HANDING_OVER, TAKEN, READ)
        return under_way or bool(start and start.state in going_on), "/"
    found = controller_store(request).new_work(token.removeprefix(prefix))
    if found is None:
        return under_way, "/"
    early = str(found.result.get("early") or "")
    issue = str(found.result.get("issue") or "")
    fallback = work_href(p.work_id_of(issue)) + "/chat" if issue else "/"
    return under_way or early in {"pending", "started", "uncertain"}, fallback


def _live_page_links(request: Request, session_key: str, repository: str = "") -> dict:
    """The chat's ▶ Live prototype and ◇ Diagram chips (#3827): one live page holds both.
    The Diagram chip follows the Work page's button (``live_prototype.diagram_link``): the
    live page while the file is there, then the merged copy."""
    record = live_prototype.read(get_state(request).chat_identity_key(session_key)) or {}
    page = live_prototype.page_url(session_key)
    has_diagram = bool(record.get("diagram"))
    link = live_prototype.diagram_link(record, session_key, repository)
    return {
        # A page that holds only a diagram has no prototype to open.
        "live_prototype_url": page if record and (record.get("url") or not has_diagram) else None,
        "live_diagram_url": link[1] if link else None,
        "live_diagram_external": bool(link and link[2]),
    }


@router.get(
    "/chats/{chat_id}",
    response_class=HTMLResponse,
    dependencies=[Depends(require_access)],
    name="chat_detail",
)
async def chat_detail(
    request: Request,
    chat_id: str,
) -> Response:
    state = get_state(request)
    chat = state.chat_by_id(chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="unknown chat")
    session = state.current_session_for_chat(chat)
    if session is None:
        raise HTTPException(status_code=404, detail="chat has no available session")
    return await chat_page(request, session.key)


@router.get(
    "/sessions/{session_key}",
    response_class=HTMLResponse,
    dependencies=[Depends(require_access)],
    name="session_detail",
)
async def session_detail(
    request: Request,
    session_key: str,
) -> Response:
    """Permanent alias from any concrete leg to its durable chat.

    A chat id answers here too: a Work row whose chat had no leg in the snapshot
    links ``/sessions/<chat id>``, which used to 404 as an unknown session (#3240).
    """
    state = get_state(request)
    chat = state.chat_for_session(session_key)
    if chat is None and session_key not in state.sessions:
        chat = state.chat_by_id(session_key)
    if chat is not None:
        session = state.current_session_for_chat(chat)
        if session is None:
            raise HTTPException(status_code=404, detail="chat has no available session")
        session_key = session.key
    return await chat_page(request, session_key)
