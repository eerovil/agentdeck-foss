"""The helpers on the front page, the page a press on one opens (#6270), and the page of what
they and the stand-in use and may use (#6496)."""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..helper_use import WEEK_S, Use
from ..helpers import TOPIC, TROUBLE, hours, read_helpers, set_limit
from ..providers import PROVIDERS
from ..standin import Changed, Journal
from .deps import get_shared_fragments, get_state, get_templates
from .routes_actions import _require_same_origin

router = APIRouter()
log = logging.getLogger(__name__)

STANDIN = "stand-in"  # its row's id on the page; a helper of that name has a path of its own
#: What a helper that runs whatever the token pressure has in its settings: over any real one.
ALWAYS = 1000.0
LIMITS = (ALWAYS, 20.0, 10.0, 5.0, 0.0, -5.0, -10.0, -15.0, -20.0, -30.0, -40.0, -60.0)


def _circles(request: Request):
    service = getattr(request.app.state, "helpers", None)
    return service.circles if service is not None else ()


def render_row(request: Request) -> str:
    """The round buttons; nothing at all on a deck without helpers."""
    template = get_templates(request).get_template("partials/helpers_row.html")
    return get_shared_fragments(request).get(
        "helpers-row", (TOPIC,), (), lambda: template.render(circles=_circles(request))
    )


def helper_of_chat(request: Request, session_key: str) -> str | None:
    """The helper whose chat this is, for the chat's link to the helpers' page."""
    state = get_state(request)
    chats = [(circle.slug, circle.chat) for circle in _circles(request) if circle.chat]
    if not chats:
        return None
    chat = state.chat_identity_key(session_key)
    return next((slug for slug, key in chats if state.chat_identity_key(key) == chat), None)


@dataclass(frozen=True)
class Row:
    """One helper, or the stand-in, on the page."""

    id: str
    name: str
    emoji: str
    status: str
    href: str
    action: str
    limit: float | None  # None when its settings cannot be read
    runs: str  # what one run is called
    use: Use
    uncounted: int = 0  # conversations on a provider whose tokens have no weights

    @property
    def limits(self) -> list[tuple[float, str]]:
        values = sorted({*LIMITS, self.limit}, reverse=True)
        return [
            (value, "anything" if value >= ALWAYS else f"below {hours(value)}") for value in values
        ]


def _rows(app) -> list[Row]:
    """Every helper and the stand-in, the biggest user first. Reads files and the database."""
    now = time.time()
    service, db = app.state.helpers, app.state.control_db
    folder = Path(db.path).resolve().parent / "standin"
    accounts = list(app.state.accounts)
    scales = {f"{acc.provider}:{acc.label}": acc.week_scale for acc in app.state.config.accounts}
    helpers = read_helpers(service.directory) if service is not None else []
    sources = {
        helper.slug: [
            (path, scales.get(account.key, 1.0))
            for account in accounts
            for path in PROVIDERS[account.provider_id].folder_transcripts(account, helper.path)
        ]
        for helper in helpers
    }
    journal = Journal(db)
    since = datetime.fromtimestamp(now - WEEK_S, UTC)
    try:
        switch, limit = journal.switch(), journal.limit()
        asked = db._query_or_raise(
            "SELECT count(*) FROM standin_turns WHERE created>=?", (since.isoformat(),)
        )[0][0]
    except (Changed, sqlite3.Error):
        log.warning("Stand-in unavailable on the helpers' page", exc_info=True)
        switch = limit = None
        asked = 0
    account = next((a for a in accounts if switch and a.key == switch.account), None)
    if account is not None:  # it keeps its transcript in a home of its own
        home = replace(account, root=folder / "private")
        files = PROVIDERS[account.provider_id].folder_transcripts(home, folder)
        # "/" cannot be in a folder's name, so no helper has this key.
        sources["/standin"] = [(path, scales.get(account.key, 1.0)) for path in files]
    used = app.state.helper_use.read(sources, now=now)
    circles = {circle.slug: circle for circle in (service.circles if service else ())}
    rows = [
        Row(
            STANDIN,
            "Stand-in",
            "🤖",
            "Status unavailable." if switch is None else "On." if switch.enabled else "Off.",
            "/standin",
            "/standin/limit",
            limit,
            "question",
            replace(used.get("/standin", Use()), runs=asked),
        )
    ]
    for helper in helpers:
        circle, settings = circles.get(helper.slug), helper.settings
        rows.append(
            Row(
                f"helper-{helper.slug}",
                settings.name if settings else helper.slug,
                settings.emoji if settings else "❔",
                helper.error or (circle.why if circle else "Off." if not settings.on else "On."),
                f"/helpers/{helper.slug}",
                f"/helpers/{helper.slug}/limit",
                settings.limit if settings else None,
                "conversation",
                used[helper.slug],
                _uncounted(app, circle.chat if circle else None, since),
            )
        )
    return sorted(rows, key=lambda row: -row.use.week)


def _uncounted(app, chat: str | None, since: datetime) -> int:
    if not chat:
        return 0
    provider = {account.key: PROVIDERS[account.provider_id] for account in app.state.accounts}
    legs = app.state.control_db._query_or_raise(
        "SELECT session_key FROM chat_legs WHERE added_at>=? AND chat_id="
        "(SELECT chat_id FROM chat_legs WHERE session_key=?)",
        (since.isoformat(), chat),
    )
    keys = (key.rpartition(":")[0] for (key,) in legs)
    return sum(key in provider and not provider[key].fitted_weights for key in keys)


@router.get("/helpers", response_class=HTMLResponse)
async def helpers_page(request: Request) -> Response:
    """What the helpers and the stand-in use, and the token pressure each may start at."""
    from .render import usage_gap

    app = request.app
    rows = await asyncio.to_thread(_rows, app)
    gap = usage_gap(app.state.accounts, get_state(request))
    return get_templates(request).TemplateResponse(
        request,
        "helpers.html",
        {
            "rows": rows,
            "total": sum((row.use for row in rows), Use()),
            "pressure": hours(gap.hours) if gap is not None else None,
        },
        headers={"Cache-Control": "no-store"},
    )


def _limit(value: float) -> float:
    if not math.isfinite(value) or not -ALWAYS <= value <= ALWAYS:
        raise HTTPException(422, "a limit is hours of token pressure")
    return value


@router.post("/helpers/{slug}/limit")
async def helper_limit(request: Request, slug: str, limit: float = Form()) -> Response:
    _require_same_origin(request)
    service = request.app.state.helpers
    try:
        if service is None:
            raise LookupError(slug)
        await asyncio.to_thread(set_limit, service.directory, slug, _limit(limit))
    except LookupError:
        raise HTTPException(404, "no such helper") from None
    except (OSError, ValueError) as exc:
        raise HTTPException(409, f"The limit was not changed. {exc}") from exc
    return RedirectResponse(f"/helpers#helper-{slug}", status_code=303)


@router.post("/standin/limit")
async def standin_limit(request: Request, limit: float = Form()) -> Response:
    _require_same_origin(request)
    journal = Journal(request.app.state.control_db)
    await asyncio.to_thread(journal.set_limit, _limit(limit))
    return RedirectResponse(f"/helpers#{STANDIN}", status_code=303)


@router.get("/helpers/{slug}", response_class=HTMLResponse)
async def helper(request: Request, slug: str) -> Response:
    """The helper's chat. Before its first look, or in trouble, a page that says why."""
    circle = next((item for item in _circles(request) if item.slug == slug), None)
    if circle is None:
        raise HTTPException(404, "no such helper")
    chat = get_state(request).chat_path_for_session(circle.chat) if circle.chat else ""
    if chat and circle.state != TROUBLE:
        request.app.state.helpers.opened(circle)
        return RedirectResponse(chat, status_code=303)
    return get_templates(request).TemplateResponse(
        request, "helper.html", {"circle": circle, "chat": chat}
    )
