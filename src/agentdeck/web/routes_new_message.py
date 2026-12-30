"""A new message from the Messages tab or a Work's page (#6482), to someone the owner already has
a chat with, or as a brand new email (#6525). The owner writes it, or an agent leaves it as a
draft. It is kept and sent as any other message of a conversation is (``work_drafts``)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ..work_drafts import MOST, TOPIC, Refused, hand_over, may_read
from ..work_overview import work_href
from ..work_threads import MATTER, OWNER, PLACE, ThreadLink, Unavailable
from .deps import get_config, get_control_db, get_templates, require_access
from .routes_messages import _go, _moved, _projects, ask_about
from .routes_work_threads import _faults, _Reader, _require_origin

router = APIRouter(dependencies=[Depends(require_access)])

AWAY = "The messages cannot be read right now. Nothing was sent."
ORDER = "Write a new message to this chat, as a new topic. What it should say:\n\n"
MAIL = (
    "This is a brand new email to {}: there is no conversation to read. Start the draft with a"
    " line `Subject: ` and the subject.\n\n"
)


def _form(request: Request, part: str, **context) -> HTMLResponse:
    response = get_templates(request).TemplateResponse(
        request, "partials/new_message.html", {"part": part, **context}
    )
    response.headers["Cache-Control"] = "no-store"
    return response


async def _asked(request: Request) -> tuple[_Reader, dict[str, str], str]:
    """Who asks, what the form says and the Work it is for, or none. Always a POST, so that
    names and words are in no address and no log."""
    _require_origin(request)
    form = {key: str(value) for key, value in (await request.form()).items()}
    work = form.get("work", "")
    if work.startswith((PLACE, MATTER)):
        raise HTTPException(status_code=404, detail="not a Work")
    reader = _Reader(request, work or PLACE)
    return reader, form, reader.id if work else ""


async def _place(reader: _Reader, id: str) -> dict | None:
    found = (await reader.read("places", ("id", id or "-")))["places"]
    return next((one for one in found if one["id"] == id), None)


def _agents(request: Request, work: str, place: dict) -> list[str]:
    """The projects whose agent may write there. In a Work only its own agent does."""
    if not work:
        return _projects(request, [place])
    db = get_control_db(request)
    project = db.repository_for(work)
    allowed = may_read(get_config(request).messages.clients_of(project), place)
    return [project] if allowed and db.has_agent(work) else []


def _taken(request: Request, work: str, place: str) -> tuple[str, str]:
    """Why nothing new goes to that chat now, and the page where it can go on; or two empty ones."""
    db = get_control_db(request)
    if waits := db.open_drafts([place]).get(place):
        why = "Not sent: another message waits in that chat. Send or close it first."
        return why, work_href(waits.work_id)
    held = db.places_of_matters().get(place, "")
    if held and work:
        return "Not sent: that chat is in use on the Messages tab.", work_href(held)
    if held and db.matter(held).start not in ("", "none"):
        return "Not sent: an agent was asked about that chat already.", work_href(held)
    return "", ""


@router.post("/new-message/people", response_class=HTMLResponse)
async def people(request: Request) -> HTMLResponse:
    _reader, _said, work = await _asked(request)
    return _form(request, "people", work=work)


@router.post("/new-message/chats", response_class=HTMLResponse)
async def chats(request: Request) -> HTMLResponse:
    reader, form, work = await _asked(request)
    try:
        answer = await reader.read("chats", ("words", form.get("words", "")))
    except Unavailable:
        return _form(request, "note", note=AWAY)
    found = {"chats": answer["chats"], "people": answer.get("people", [])}
    return _form(request, "chats", work=work, faults=_faults(answer), **found)


@router.post("/new-message/write", response_class=HTMLResponse)
async def write(request: Request) -> HTMLResponse:
    reader, form, work = await _asked(request)
    try:
        place = await _place(reader, form.get("place", ""))
    except Unavailable:
        return _form(request, "note", note=AWAY)
    if place is None:
        return _form(request, "note", note="That chat is not kept any more.")
    projects = _agents(request, work, place)
    return _form(request, "write", work=work, place=place, projects=projects, id=str(uuid.uuid4()))


@router.post("/new-message", response_class=HTMLResponse)
async def send(request: Request) -> Response:
    """The press: hand the owner's words over once for the form's id, or ask an agent. A refusal
    is only its reason, so what was typed stays."""
    from .routes_actions import _reserved_secret_refusal

    reader, form, work = await _asked(request)
    text = form.get("text", "").replace("\r\n", "\n").strip()
    try:
        id = str(uuid.UUID(form.get("id", "")))
    except ValueError:
        raise HTTPException(status_code=422, detail="the press carried no usable id") from None
    try:
        place = await _place(reader, form.get("place", ""))  # only the owner goes on
    except Unavailable:
        return _form(request, "note", note=AWAY)
    db = get_control_db(request)
    if done := db.draft(id):  # pressed before: show what that press made
        return _sent(done.work_id, work)
    if place is None:
        return _form(request, "note", note="That chat is not kept any more. Nothing was sent.")
    order = MAIL.format(place["address"]) if place.get("address") else ""
    if order and text and form.get("who") != "agent":
        subject = " ".join(form.get("subject", "").split())
        if not subject:
            return _form(request, "note", note="Write a subject first. Nothing was sent.")
        text = f"Subject: {subject}\n\n{text}"
    if not text or len(text) > MOST:
        return _form(request, "note", note=f"Write 1 to {MOST} characters.")
    if work and db.scheduled_message_state(f"new-message:{id}"):  # asked by this very press
        return _told(request)
    why, where = _taken(request, work, place["id"])
    if why:
        return _form(request, "note", note=why, href=where)
    if form.get("who") == "agent" and not work:
        project = form.get("repository", "")
        url, note = ask_about(request, PLACE + place["id"], [place], text, project, order + ORDER)
        return _go(url) if url else _form(request, "note", note=note)
    seen = place["last"]["id"]
    if form.get("who") == "agent":
        if why := _reserved_secret_refusal(text):
            return _form(request, "note", note=f"{why}.")
        if not _agents(request, work, place) or not db.ask_for_message(
            work, id, place["id"], seen == TOPIC, order + text
        ):
            return _form(request, "note", note="This Work's agent cannot write there.")
        _moved(request)
        return _told(request)
    try:
        target = work or db.open_matter(place)[0]
    except Refused as exc:
        return _form(request, "note", note=f"Not sent: {exc}.")
    link = ThreadLink(work, place["id"], place["service"], place["link"], OWNER) if work else None
    reply = db.own_reply(id, place["id"], target, text, seen, link)
    if reply is None and db.draft(id) is None:
        note = "Not sent: another message waits in that chat. Send or close it first."
        return _form(request, "note", note=note)
    if reply is not None:
        await hand_over(reader.socket, db, reply, seen, False)
    _moved(request)
    return _sent(target, work)


def _told(request: Request) -> HTMLResponse:
    response = _form(request, "asked")
    response.headers["HX-Retarget"] = "#new-message-body"
    return response


def _sent(target: str, work: str) -> Response:
    """A Work's page shows it by itself. Without a Work, go to the page that does."""
    if work:
        return Response(status_code=204, headers={"HX-Trigger": "new-message-sent"})
    return _go(work_href(target))
