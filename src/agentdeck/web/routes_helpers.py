"""The helpers on the front page, and the page a press on one opens (#6270)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..helpers import TOPIC, TROUBLE
from .deps import get_shared_fragments, get_state, get_templates

router = APIRouter()


def _circles(request: Request):
    service = getattr(request.app.state, "helpers", None)
    return service.circles if service is not None else ()


def render_row(request: Request) -> str:
    """The round buttons; nothing at all on a deck without helpers."""
    template = get_templates(request).get_template("partials/helpers_row.html")
    return get_shared_fragments(request).get(
        "helpers-row", (TOPIC,), (), lambda: template.render(circles=_circles(request))
    )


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
