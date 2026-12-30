"""The Work page's conversations with people (#6471), read from the message program on this
host each time and never kept.

Unlike the rest of the deck these ask who is looking: the login the private network's proxy
adds must be the one the message program names as its owner. A program running as the owner on
this computer can pass that; it stops other people on the network, not local programs.
"""

from __future__ import annotations

import ipaddress
import re
import uuid
from datetime import UTC, datetime

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

from ..work_drafts import (
    DIRECT,
    MOST,
    QUIET,
    SENDING,
    TOPIC,
    Draft,
    Refused,
    clients_in,
    hand_over,
    may_read,
    owner_writing,
    try_again,
    when,
)
from ..work_overview import work_href
from ..work_threads import HELPER, MATTER, OWNER, PLACE, ThreadLink, Unavailable, ask, fetch, give
from .deps import (
    get_config,
    get_control_db,
    get_state,
    get_templates,
    report_job,
    require_access,
    resolve_current_leg,
)
from .routes_actions import _require_same_origin
from .routes_works import _resolve
from .work_view import WORK_INPUTS_TOPIC

router = APIRouter(dependencies=[Depends(require_access)])

LOGIN = "tailscale-user-login"
# What a service's state means for the reader. "never-read" is one that is not set up.
STATES = {
    "signed-out": "sign-in has ended, so newer messages are missing",
    "failing": "cannot be read now, so newer messages may be missing",
    "old": "has not been read lately, so newer messages may be missing",
}


GONE = "That conversation is not kept any more, so it was not connected."


class _Reader:
    """One person's reads, each checked against the owner the answer names."""

    def __init__(self, request: Request, work_id: str) -> None:
        config = get_config(request)
        ref, canonical = _resolve(work_id)
        self.ticketless = work_id.startswith((PLACE, MATTER))
        if not config.messages.socket or not (canonical or self.ticketless):
            raise HTTPException(status_code=404, detail="no conversations here")
        logins = request.headers.getlist(LOGIN)
        # Reachable without the proxy, anyone could write the header themselves.
        if len(logins) != 1 or not logins[0] or not _loopback(config.server.bind):
            raise _not_yours()
        self.id = work_id if self.ticketless else ref.work_id
        self.socket, self.login = config.messages.socket, logins[0]

    def links(self, db) -> list[ThreadLink]:
        """The Work's conversations, or the one that has no Work."""
        if self.id.startswith(PLACE):
            return [ThreadLink(self.id, self.id.removeprefix(PLACE), "", None, OWNER)]
        return db.work_threads(self.id)

    async def read(self, path: str, *params: tuple[str, str]) -> dict:
        answer = await ask(self.socket, path, params)
        if answer.get("owner") != self.login:
            raise _not_yours()
        return answer

    async def own(self, path: str, *params: tuple[str, str]) -> dict:
        """With the owner's private mail too (#6532). Only for what this person alone is shown:
        what connects a conversation or reaches an agent uses ``read``, for which private mail
        does not exist. The program gives it only for its owner's own login."""
        return await self.read(path, *params, ("personal", self.login))


def _require_origin(request: Request) -> None:
    if not request.headers.get("origin"):
        raise HTTPException(status_code=403, detail="no origin")
    _require_same_origin(request)


def _loopback(bind: str) -> bool:
    try:
        return ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return bind == "localhost"


def _not_yours() -> HTTPException:
    return HTTPException(status_code=403, detail="only the owner of the messages may see them")


def _page(request: Request, reader: _Reader, name: str, **context) -> HTMLResponse:
    base = work_href(reader.id) + "/threads"
    response = get_templates(request).TemplateResponse(
        request,
        "partials/work_threads.html",
        {
            "part": name,
            "read_url": f"/partials{base}",
            "press_url": base,
            "when": _when,
            "alone": reader.id.startswith(PLACE),
            "ticketless": reader.ticketless,
            "own_key": lambda place: (
                f"{get_control_db(request).own_replies(place)}-"
                f"{uuid.uuid5(uuid.NAMESPACE_URL, place).hex[:12]}"
            ),
            "new_id": lambda: str(uuid.uuid4()),
            **context,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _away(request: Request, reader: _Reader, note: str = "", slot: str = "people"):
    """The messages cannot be read now. It is said beside what the page shows, never instead of
    it: words being typed stay."""
    response = _page(request, reader, "unavailable", note=note, slot=slot)
    response.headers["HX-Retarget"] = f"#work-{slot}-note"
    response.headers["HX-Reswap"] = "innerHTML"
    return response


def _faults(answer: dict, only: set[str] | None = None) -> list[str]:
    return [
        f"{one['name']}: {STATES[one['state']]}"
        for one in answer["services"]
        if one["state"] in STATES and (only is None or one["name"] in only)
    ]


def _when(value: str) -> datetime:
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return datetime.now(UTC)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


async def _list(request: Request, reader: _Reader, opened: list[str], note: str = ""):
    """The linked threads, the one with the newest message first. ``opened`` keeps its
    messages, so a new one does not shut what is being read."""
    db = get_control_db(request)
    links = reader.links(db)
    drafts = db.open_drafts(link.place for link in links)
    try:
        # Asked with no link too, since only the answer says whether this is the owner.
        ids = [link.place for link in links] or ["-"]
        answer = await reader.own("places", *(("id", one) for one in ids))
        places = {place["id"]: place for place in answer["places"]}
        messages = {
            place: await reader.own("messages", ("place", place))
            for place in dict.fromkeys([*opened, *drafts])
            if place in places
        }
    except Unavailable:
        return _away(request, reader)
    rows = [(link, places.get(link.place)) for link in links]
    rows.sort(key=lambda row: row[1]["last"]["created"] if row[1] else "", reverse=True)
    services = {place["service"] for place in places.values()} | {link.service for link in links}
    return _page(
        request,
        reader,
        "list",
        rows=rows,
        messages=messages,
        faults=_faults(answer, services),
        note=note,
        drafts=drafts,
        # Its own page has no Done then: the Messages tab always lists what a Work has (#6642).
        in_work=reader.id.startswith(PLACE) and reader.id.removeprefix(PLACE) in db.linked_places(),
        # Told to an agent only by the owner's press when it does not go by itself.
        news={one.place: one for one in db.thread_news(reader.id) if one.chat_id},
    )


@router.get("/partials/works/{work_id:path}/threads", response_class=HTMLResponse)
async def work_threads(request: Request, work_id: str) -> HTMLResponse:
    reader = _Reader(request, work_id)
    return await _list(request, reader, request.query_params.getlist("open"))


@router.get("/partials/works/{work_id:path}/threads/read", response_class=HTMLResponse)
async def work_thread(request: Request, work_id: str, place: str) -> HTMLResponse:
    """One linked thread's messages, read when it is opened."""
    reader = _Reader(request, work_id)
    links = reader.links(get_control_db(request))
    if all(link.place != place for link in links):
        raise HTTPException(status_code=404, detail="not connected to this Work")
    try:
        answer = await reader.own("messages", ("place", place))
    except Unavailable:
        return _page(request, reader, "unavailable")
    drafts = get_control_db(request).open_drafts([place])
    return _page(request, reader, "messages", read=answer, id=place, drafts=drafts)


@router.post("/works/{work_id:path}/threads/find", response_class=HTMLResponse)
async def find_threads(request: Request, work_id: str) -> HTMLResponse:
    """Conversations the owner may connect: the newest, or those with every word. A POST only
    to keep the words out of the address, and so out of the logs."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    words = str((await request.form()).get("words") or "")
    try:
        answer = await reader.read("places", ("words", words))
    except Unavailable:
        return _page(request, reader, "unavailable")
    linked = {link.place for link in reader.links(get_control_db(request))}
    return _page(
        request,
        reader,
        "found",
        places=[place for place in answer["places"] if place["id"] not in linked],
    )


@router.post("/works/{work_id:path}/threads", response_class=HTMLResponse)
async def press_thread(request: Request, work_id: str) -> HTMLResponse:
    """Connect or disconnect one thread, and answer with the list as it is now."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    form = await request.form()
    place, connect = str(form.get("place") or ""), form.get("action") == "connect"
    try:
        answer = await reader.read("places", ("id", place))
    except Unavailable:
        return _away(request, reader, "Nothing was changed.")
    found = next((one for one in answer["places"] if one["id"] == place), None)
    store, note = get_control_db(request), ""
    if reader.ticketless and (connect or len(reader.links(store)) < 2):
        from .routes_messages import add_place

        if connect and found:
            return await add_place(request, reader, found)
        note = GONE if connect else "A matter keeps at least one conversation."
    elif not connect:
        if not store.disconnect_place(reader.id, place):
            note = "A message to this conversation is not settled yet, so it stays connected."
        _scheduled(request)
    elif found is None:
        note = GONE
    else:
        try:
            store.connect_thread(
                ThreadLink(reader.id, place, found["service"], found["link"], OWNER)
            )
        except Refused as exc:
            note = f"Not connected: {exc}."
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    return await _list(request, reader, [str(one) for one in form.getlist("open")], note)


@router.post("/works/{work_id:path}/threads/draft", response_class=HTMLResponse)
async def press_draft(request: Request, work_id: str) -> HTMLResponse:
    """The owner's word on a draft: send exactly this text, or do not. The only way one is
    sent (#6479); no route for agents approves."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    form = await request.form()
    try:
        await reader.read("places", ("id", "-"))  # only the owner goes on
    except Unavailable:
        return _away(request, reader, "Nothing was sent.")
    db, note = get_control_db(request), ""
    draft = db.draft(str(form.get("draft") or ""))
    shown = draft is not None and any(draft.place == link.place for link in reader.links(db))
    revision = str(form.get("revision") or "")
    text = str(form.get("text") or "").replace("\r\n", "\n").strip()
    if not shown or not revision.isdecimal():
        note = "That message has changed or is gone. Nothing was sent."
    elif form.get("action") == "dismiss":
        db.dismiss_draft(draft.id, int(revision))
    elif form.get("action") == "again":
        if db.take_again(draft.id, int(revision)):
            await try_again(reader.socket, db, draft, reader.login)
    elif form.get("action") != "send" or not text or len(text) > MOST:
        note = f"Write 1 to {MOST} characters. Nothing was sent."
    elif db.take_draft(draft.id, int(revision), text):
        taken = db.draft(draft.id)
        # An agent's draft never reaches private mail, so only the owner's own words name them.
        personal = "" if taken.chat_id else reader.login
        seen, everyone = str(form.get("seen") or ""), form.get("all") == "1"
        await hand_over(reader.socket, db, taken, seen, everyone, personal)
    elif draft.state != SENDING:
        note = "That message has changed. Look at it again."
    _scheduled(request)
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    return await _list(request, reader, [str(one) for one in form.getlist("open")], note)


@router.post("/works/{work_id:path}/threads/reply", response_class=HTMLResponse)
async def own_reply(request: Request, work_id: str) -> HTMLResponse:
    """The owner's own message (#6480), handed over as an approved draft is: once for its id."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    form = await request.form()
    place, note = str(form.get("place") or ""), ""
    text = str(form.get("text") or "").replace("\r\n", "\n").strip()
    try:
        id = str(uuid.UUID(str(form.get("id") or "")))
    except ValueError:
        raise HTTPException(status_code=422, detail="the press carried no usable id") from None
    try:
        await reader.read("places", ("id", "-"))  # only the owner goes on
    except Unavailable:
        return _away(request, reader, "Nothing was sent.")
    db = get_control_db(request)
    if all(link.place != place for link in reader.links(db)):
        note = "That conversation is not here any more. Nothing was sent."
    elif not text or len(text) > MOST:
        note = f"Write 1 to {MOST} characters. Nothing was sent."
    elif reply := db.own_reply(id, place, reader.id, text, str(form.get("seen") or "")):
        everyone = form.get("all") == "1"
        await hand_over(reader.socket, db, reply, reply.seen, everyone, reader.login)
    elif db.draft(id) is None:
        note = "Another message waits there. Send or close it first."
    _scheduled(request)
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    return await _list(request, reader, [str(one) for one in form.getlist("open")], note)


@router.post("/works/{work_id:path}/threads/tell", response_class=HTMLResponse)
async def tell_agent(request: Request, work_id: str) -> HTMLResponse:
    """The owner wakes the Work's agent for what people wrote, on a finished Work too."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    form = await request.form()
    try:
        await reader.read("places", ("id", "-"))
    except Unavailable:
        return _away(request, reader, "Nothing was changed.")
    db = get_control_db(request)
    for one in db.thread_news(reader.id):
        if one.place == form.get("place") and one.chat_id:
            db.tell_news(one)
    _scheduled(request)
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    return await _list(request, reader, [str(one) for one in form.getlist("open")])


async def _press(request: Request, work_id: str) -> tuple[_Reader, dict[str, str], bool]:
    """A press on one conversation, its fields, and whether the messages can be reached now.
    Only the owner gets this far, and only with a conversation of this page."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    form = {name: str(value) for name, value in (await request.form()).items()}
    try:
        await reader.read("places", ("id", "-"))
    except Unavailable:
        return reader, form, False
    if all(link.place != form.get("place") for link in reader.links(get_control_db(request))):
        raise HTTPException(status_code=404, detail="not connected here")
    return reader, form, True


@router.post("/works/{work_id:path}/threads/seen")
async def seen_thread(request: Request, work_id: str) -> Response:
    """These messages came into the owner's sight (#6532): read here and in the service. One that
    fails is told nowhere, as the next opening tries again."""
    reader, form, there = await _press(request, work_id)
    said: dict = {}
    if there:
        body = {"place": form["place"], "message": form.get("message", "")}
        try:
            _code, said = await give(reader.socket, "seen", {**body, "personal": reader.login})
        except Unavailable:
            pass
    # An open list beside this page takes the bold off.
    headers = {"HX-Trigger": "messages-seen"} if said.get("unread") else {}
    return Response(status_code=204, headers=headers)


@router.post("/works/{work_id:path}/threads/client", response_class=HTMLResponse)
async def choose_client(request: Request, work_id: str) -> HTMLResponse:
    """Whose conversation this is, all its threads too: one client, several, none, or what the
    message program's own settings say."""
    reader, form, there = await _press(request, work_id)
    note, code = "Messages unavailable right now. Nothing was changed.", 0
    if there:
        fields = await request.form()
        picked = [str(one) for one in fields.getlist("client")]
        client = None if form.get("usual") else picked if len(picked) > 1 else "".join(picked)
        try:
            place = (await reader.read("messages", ("place", form["place"])))["place"]
            body = {"conversation": place["conversation"] if place else "", "client": client}
            code, _said = await give(reader.socket, "client", body)
        except Unavailable:
            code = 0
        note = "" if code == 200 else "The client was not changed. Look at it again."
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    opened = [str(one) for one in (await request.form()).getlist("open")]
    response = await _list(request, reader, opened, note)
    if code == 200:  # who may be asked beside it follows the client
        response.headers["HX-Trigger"] = "client-chosen"
    return response


@router.post("/works/{work_id:path}/threads/pictures")
async def thread_pictures(request: Request, work_id: str) -> Response:
    """One message's pictures as the message program gives them, kept nowhere."""
    reader, form, there = await _press(request, work_id)
    asked = httpx.Request(
        "POST", "http://messages/v1/pictures", json={"message": form.get("message", "")}
    )
    try:
        code, headers, content = await fetch(reader.socket, asked, 30) if there else (503, {}, b"")
    except Unavailable:
        code, headers, content = 503, {}, b""
    kind = headers.get("content-type", "")
    if code != 200 or not kind.startswith("multipart/form-data"):
        code, kind, content = (429 if code == 429 else 502), "text/plain", b""
    return Response(content, code, {"Content-Type": kind, "Cache-Control": "no-store"})


def _scheduled(request: Request) -> None:
    """A message may have been stored for an agent: the delivery looks now."""
    messages = getattr(request.app.state, "scheduled_messages", None)
    if messages is not None:
        messages.note_stored()


# --- An agent's side: it leaves a draft and reads its own ---


class DraftRequest(BaseModel):
    place: str
    text: str
    work_id: str = ""
    topic: bool = False  # a new topic in the space that ``place`` names


def _told(draft: Draft) -> dict:
    fields = ("id", "place", "work_id", "text", "state", "reason", "created_at")
    return {name: getattr(draft, name) for name in fields}


def _from_helper(request: Request, session) -> bool:
    """Whether this is a helper's chat (#6492). None is known before the helpers' first pass."""
    same, helpers = get_state(request).chat_identity_key, request.app.state.helpers
    return session is not None and same(session.key) in {
        same(circle.chat) for circle in (helpers.circles if helpers else ()) if circle.chat
    }


@router.post("/api/sessions/{session_key}/drafts")
async def leave_draft(request: Request, session_key: str, body: DraftRequest) -> dict:
    """Leave a message for the owner to approve (#6479). Nothing is sent here."""
    from .routes_api import _message_clients

    socket, text = get_config(request).messages.socket, body.text.strip()
    if not socket:
        raise HTTPException(status_code=404, detail="this deck has no messages")
    if not text or len(text) > MOST or text.startswith("/issue"):
        raise HTTPException(status_code=422, detail=f"write 1 to {MOST} characters of plain text")
    _account, session, _provider = resolve_current_leg(request, session_key)
    chat_id = get_state(request).chat_identity_key(session.key)
    db = get_control_db(request)
    matter = db.matter_of_chat(chat_id)
    helper = _from_helper(request, session)
    if helper:  # it answers in any conversation of a known client, whichever Work has it (#6533)
        work_id, clients = PLACE + body.place, []
    elif matter is not None and not matter.became:
        work_id = matter.id
        if not body.topic and body.place not in {link.place for link in db.work_threads(work_id)}:
            raise HTTPException(
                status_code=409,
                detail="join that conversation to the matter first: POST"
                " /api/sessions/<key>/matter with its place",
            )
        clients = get_config(request).messages.clients_of(matter.repository)
    else:
        work_id = report_job(request, session.key, body.work_id)
        clients = await _message_clients(request, session.key)
    try:
        read = await ask(socket, "messages", [("place", body.place)])
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail="the messages cannot be read now") from exc
    place, messages = read["place"], read["messages"]
    if place is None or not (clients_in(place) if helper else may_read(clients, place)):
        raise HTTPException(
            status_code=403, detail="no such conversation among those this chat may read"
        )
    new = place["last"]["id"] == TOPIC
    if new and helper:
        raise HTTPException(status_code=422, detail="a helper only answers what somebody wrote")
    if new != body.topic:
        raise HTTPException(
            status_code=422,
            detail='give a thread of this space, or the space and "topic": true for a new topic',
        )
    if not new and place["id"] == place["conversation"] and place["kind"] not in (*DIRECT, "MAIL"):
        raise HTTPException(status_code=422, detail="give a thread of this space, not the space")
    if place.get("address") and not re.match(r"Subject: *\S.*\n\s*\S", text):
        raise HTTPException(
            status_code=422, detail="start a new email with a line `Subject: ...`, then its text"
        )
    own = db.last_sent_texts(place["id"], datetime.now(UTC) - 2 * QUIET)
    if writing := owner_writing(messages, own):
        db.remind_to_draft(
            chat_id, place["id"], writing["id"], when(writing["created"]) + QUIET
        )
        _scheduled(request)
        raise HTTPException(
            status_code=409,
            detail="the owner is writing there now, so nothing was left. You get a message"
            " here when to look again; do not wait for it",
        )
    try:
        if new and matter is not None and not matter.became:
            db.join_matter(work_id, place, "agent")
        draft = db.add_draft(
            place["id"], place["service"], place["link"], work_id, chat_id, text,
            place["last"]["id"],
        )
    except Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    return {**_told(draft), "next": "The owner decides on these conversations' page. You get a"
            " message here when it is sent or turned down, and when someone answers. Do not wait."}


class LinkRequest(BaseModel):
    place: str
    work: str
    why: str


@router.post("/api/sessions/{session_key}/threads")
async def link_thread(request: Request, session_key: str, body: LinkRequest) -> dict:
    """A helper connects a conversation to the Work it is about (#6492). Never across clients,
    so a project that may read every client counts as none here."""
    config, why = get_config(request), " ".join(body.why.split())
    if not config.messages.socket:
        raise HTTPException(status_code=404, detail="this deck has no messages")
    _account, session, _provider = resolve_current_leg(request, session_key)
    if request.app.state.helpers and not request.app.state.helpers.circles:
        raise HTTPException(status_code=503, detail="the deck has just started")
    if not _from_helper(request, session):
        raise HTTPException(status_code=403, detail="only a helper connects conversations")
    if not why or len(why) > 120:
        raise HTTPException(status_code=422, detail="say why in 1 to 120 characters")
    ref, _canonical = _resolve(body.work)
    if ref is None:
        raise HTTPException(status_code=422, detail="name the Work as owner/repo#number")
    try:
        read = await ask(config.messages.socket, "places", [("id", body.place)])
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail="the messages cannot be read now") from exc
    place = next((one for one in read["places"] if one["id"] == body.place), None)
    if place is None or not clients_in(place):
        raise HTTPException(status_code=404, detail="no such conversation of a known client")
    if place["id"] == place["conversation"] and place["kind"] != "MAIL":
        raise HTTPException(
            status_code=422,
            detail="only a thread, a mail or one subject of a chat can be connected",
        )
    if not clients_in(place) & set(config.messages.clients_of(ref.repository)):
        raise HTTPException(status_code=403, detail="that Work is not of this client")
    try:
        new = get_control_db(request).suggest_thread(
            ThreadLink(ref.work_id, place["id"], place["service"], place["link"], HELPER, why)
        )
    except Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)
    return {"work_id": ref.work_id, "connected": new, "already": not new}


@router.get("/api/sessions/{session_key}/drafts")
async def own_drafts(request: Request, session_key: str) -> dict:
    _account, session, _provider = resolve_current_leg(request, session_key)
    chat_id = get_state(request).chat_identity_key(session.key)
    return {"drafts": [_told(one) for one in get_control_db(request).drafts_of_chat(chat_id)]}
