"""The helpers on the front page, the page a press on one opens (#6270), and the page of what
they use and may use (#6496)."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..helper_use import WEEK_S, Use
from ..helpers import TOPIC, TROUBLE, hours, read_helpers, set_limit
from ..providers import PROVIDERS
from .deps import get_shared_fragments, get_state, get_templates
from .routes_actions import _require_same_origin

router = APIRouter()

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
    """One helper on the page."""

    slug: str
    name: str
    emoji: str
    status: str
    limit: float | None  # None when its settings cannot be read
    use: Use
    uncounted: int = 0  # conversations on a provider whose tokens have no weights

    @property
    def limits(self) -> list[tuple[float, str]]:
        values = sorted({*LIMITS, self.limit}, reverse=True)
        return [
            (value, "anything" if value >= ALWAYS else f"below {hours(value)}") for value in values
        ]


def _rows(app) -> list[Row]:
    """Every helper, the biggest user first. Reads files and the database."""
    now = time.time()
    service = app.state.helpers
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
    since = datetime.fromtimestamp(now - WEEK_S, UTC)
    used = app.state.helper_use.read(sources, now=now)
    circles = {circle.slug: circle for circle in (service.circles if service else ())}
    rows = []
    for helper in helpers:
        circle, settings = circles.get(helper.slug), helper.settings
        rows.append(
            Row(
                helper.slug,
                settings.name if settings else helper.slug,
                settings.emoji if settings else "❔",
                helper.error or (circle.why if circle else "Off." if not settings.on else "On."),
                settings.limit if settings else None,
                used[helper.slug],
                _uncounted(app, circle.chat if circle else None, since),
            )
        )
    return sorted(rows, key=lambda row: -row.use.week)


def _uncounted(app, chat: str | None, since: datetime) -> int:
    if not chat:
        return 0
    provider = {account.key: PROVIDERS[account.provider_id] for account in app.state.accounts}
    found = app.state.control_db.chats.chat_of(chat)
    sessions = found.sessions if found is not None else ()
    keys = (s.key.rpartition(":")[0] for s in sessions if s.added_at >= since)
    return sum(key in provider and not provider[key].fitted_weights for key in keys)


@router.get("/helpers", response_class=HTMLResponse)
async def helpers_page(request: Request) -> Response:
    """What the helpers use, and the token pressure each may start at."""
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
