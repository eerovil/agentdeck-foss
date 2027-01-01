"""The front page's Messages tab and matters without a ticket (#6480): every conversation with
people (#6642), and the agent the owner asks about one that no Work holds. Read as a Work's
conversations are (``routes_work_threads``): only for their owner, and nothing they say is kept."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import matters, new_work
from ..services_link import MESSAGES
from ..work_claims import own_assignee
from ..work_controller import policy
from ..work_controller.first_message import first_message
from ..work_drafts import MESSAGES_COMMAND, MOST, TOPIC, Refused, clients_in, may_read
from ..work_overview import work_href
from ..work_threads import MATTER, OWNER, PLACE, ThreadLink, Unavailable, ask, fetch
from . import new_work_start
from .deps import (
    get_config,
    get_control_db,
    get_state,
    get_templates,
    require_access,
    resolve_current_leg,
)
from .routes_controller import controller_store
from .routes_sse import HEARTBEAT_S, format_sse
from .routes_work_threads import _away, _faults, _list, _page, _Reader, _require_origin, _scheduled
from .work_view import WORK_INPUTS_TOPIC

router = APIRouter(dependencies=[Depends(require_access)])

PRIVATE = "Personal Gmail"  # the message program's name for the owner's private mail
_faces = asyncio.Semaphore(3)  # the message program turns away a fourth at a time
PAGE = 60
SCREEN = 40  # rows shown at first, and more with each "Show older"
CLIENT, NOBODYS = "client:", "none"  # what the tab's buttons ask for, beside "" and "private"


def _moved(request: Request) -> None:
    _scheduled(request)
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)


def _go(path: str) -> Response:
    return Response(status_code=204, headers={"HX-Redirect": path})


# --- The tab ---


@router.get("/partials/messages", response_class=HTMLResponse)
async def messages_tab(request: Request, pages: int = Query(1, ge=1, le=25)) -> HTMLResponse:
    """What Works have, and the rest that the owner has not dealt with, the newest first."""
    return await _tab(request, pages, "", "")


@router.post("/partials/messages", response_class=HTMLResponse)
async def find_messages(
    request: Request,
    pages: int = Form(1, ge=1, le=25),
    box: str = Form(""),
    words: str = Form("", max_length=200),
) -> HTMLResponse:
    """The same, of one client (#6622), of the owner's private mail or with these words (#6532).
    A POST only to keep the words out of the address, and so out of the logs."""
    _require_origin(request)
    return await _tab(request, pages, box, words.strip())


async def _tab(request: Request, pages: int, box: str, words: str) -> HTMLResponse:
    """It reads on past those that do not show, so a run of them never looks like the end. A
    search looks in all of them, those that are done too. What Works have is listed as well,
    with the Work's mark (#6642)."""
    reader, db = _Reader(request, PLACE), get_control_db(request)
    linked, done, drafts = db.linked_places(), db.handled_places(), db.open_drafts()
    grouped = db.places_of_matters()
    # "Done" is for what no Work has, and a search finds that too.
    done = {} if words else {place: at for place, at in done.items() if place not in linked}
    # The clients of the deck's projects, as they stand in the settings. The message program knows
    # more, such as the owner's own, which would only be an empty button.
    each = get_config(request).messages.clients.values()
    known = list(dict.fromkeys(c for clients in each for c in clients if c != "*"))
    if box not in ("", "private", *([NOBODYS] if known else []), *(CLIENT + c for c in known)):
        box = ""

    def of(row: tuple, key: str) -> bool:
        """Whether a row belongs under this button. One of several clients is under each."""
        if key == NOBODYS:
            return row[-2].isdisjoint(known)
        return not key.startswith(CLIENT) or key.removeprefix(CLIENT) in row[-2]

    found: dict[str, dict] = {}
    before, more, rows = "", True, []

    def listed(private: bool) -> list[tuple]:
        shown = {id: p for id, p in found.items() if _private(p) == private}
        return _rows(request, shown, grouped, done, drafts)

    try:
        # A matter whole, and a message that waits for the owner, however old they are.
        ids = [("id", one) for one in {*grouped, *drafts}]
        if ids and not words:
            found = {p["id"]: p for p in (await reader.own("places", *ids))["places"]}
        while more and len(rows) < SCREEN * pages:
            query = (("most", str(PAGE)), ("before", before))
            query += (("words", words),) if words else (("people", "1"),)
            answer = await reader.own("places", *query)
            page = answer["places"]
            found |= {p["id"]: p for p in page}
            rows = [row for row in listed(box == "private") if of(row, box)]
            # The next page starts at this very time, as two may share it.
            more = len(page) == PAGE and page[-1]["last"]["created"] != before
            before = page[-1]["last"]["created"] if page else before
    except Unavailable:
        return _page(request, reader, "tab", rows=[], away=True, box=box, words=words)
    # A dot where something is unread or waits for the owner, so a choice left on hides nothing.
    needs = [row for row in listed(False) if row[-1]]
    names = [(CLIENT + c, c[:1].upper() + c[1:]) for c in known]
    names = [("", "All"), *names, (NOBODYS, "No client")] if known else [("", "All")]
    return _page(
        request,
        reader,
        "tab",
        rows=rows,
        buttons=[
            (key, name, bool(key) and any(of(row, key) for row in needs)) for key, name in names
        ],
        drafts=drafts,
        faults=_faults(answer),
        pages=pages,
        more=more,
        href=work_href,
        box=box,
        words=words,
        linked=linked,
        emoji=db.work_emojis(linked.values()),
        work_name=_work_names(request),
        # Its chip shows once that mail is signed in, with a mark while something is unread.
        private=any(
            s["name"] == PRIVATE and s["state"] != "never-read" for s in answer["services"]
        ),
        private_unread=any(_private(p) and p.get("unread") for p in found.values()),
    )


@router.get("/partials/messages/face")
async def face(request: Request, message: str) -> Response:
    """The photo of who wrote this message (#6532), kept by the owner's browser for a day."""
    reader = _Reader(request, PLACE)
    try:
        await reader.read("places", ("id", "-"))  # is this the owner?
        async with _faces:
            asked = httpx.Request("POST", "http://messages/v1/face", json={"message": message})
            code, headers, content = await fetch(reader.socket, asked, 25)
    except Unavailable:
        code, headers, content = 503, {}, b""
    kind = headers.get("content-type", "")
    if code != 200 or not kind.startswith("image/"):
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    return Response(content, 200, {"Content-Type": kind, "Cache-Control": "private, max-age=86400"})


def _work_names(request: Request) -> Callable[[str], str]:
    """What a row calls its Work: the title, or the issue when the deck shows it no more."""
    overview = getattr(getattr(request.app.state, "work_overview", None), "overview", None)
    titles = {card.work_id: card.title for card in (overview.cards if overview else ())}
    return lambda id: titles.get(id) or id.partition(":")[2]


def _private(place: dict) -> bool:
    return bool(place.get("personal"))


def _rows(request: Request, found: dict, grouped: dict, done: dict, drafts: dict) -> list[tuple]:
    """One for each matter or conversation: its id, the conversation it shows as, how many it
    has, its agent's chat, whether something is unread, its clients, and whether it needs the
    owner. One with a message to approve comes first."""
    members: dict[str, list[dict]] = {}
    for id, place in found.items():
        members.setdefault(grouped.get(id) or PLACE + id, []).append(place)
    rows = []
    for id, places in members.items():
        waits = any(place["id"] in drafts for place in places)
        if not waits and matters.places_done(places, done):
            continue
        first = max(places, key=lambda p: (p["id"] in drafts, p["last"]["created"]))
        chat = _chat(request, id)[1] if id.startswith(MATTER) else ""
        new = any(place.get("unread") for place in places)
        clients = set().union(*map(clients_in, places))
        row = (id, first, len(places), chat, new, clients, new or waits)
        rows.append((waits, first["last"]["created"], row))
    return [row for _waits, _at, row in sorted(rows, key=lambda one: one[:2], reverse=True)]


@router.post("/works/{work_id:path}/threads/handled")
async def handled(request: Request, work_id: str) -> Response:
    """The owner is done with these conversations, each up to the newest message their page
    showed: what came since brings it back."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    form = await request.form()
    shown = dict(zip(form.getlist("place"), form.getlist("up_to"), strict=False))
    try:
        found = await reader.own("places", *(("id", str(one)) for one in shown or "-"))
        for up_to in shown.values():
            datetime.fromisoformat(str(up_to))
    except Unavailable:
        return _away(request, reader, "Nothing was changed.")
    except ValueError:
        raise HTTPException(status_code=422, detail="up to when?") from None
    db = get_control_db(request)
    for link in reader.links(db):
        if link.place in shown:
            db.handle_place(link.place, str(shown[link.place]))
    for place in found["places"]:
        if place["last"]["id"] == TOPIC and place["id"] in shown:
            db.free_place(reader.id, place["id"])
    _moved(request)
    return _go("/#messages")


# --- The page ---


def _chat(request: Request, id: str) -> tuple[str, str]:
    """The key and address of a matter's chat, or two empty ones."""
    key = get_control_db(request).matter_chat(id) if id.startswith(MATTER) else ""
    if not key:
        return "", ""
    state = get_state(request)
    return state.chat_reachable_leg_key(key) or key, state.chat_path_for_session(key)


def _shell(request: Request, id: str) -> dict[str, Any]:
    key, chat_url = _chat(request, id)
    return {
        "id": id,
        "url": work_href(id),
        "place": id.removeprefix(PLACE) if id.startswith(PLACE) else "",
        "chat_key": key,
        "chat_url": chat_url,
        "sig": get_control_db(request).messages_mark(),
    }


def chat_page_matter(request: Request, session_key: str) -> dict[str, str] | None:
    """What the page of a matter's chat carries: it is cheap, so it comes along."""
    if not get_config(request).messages.socket:
        return None
    state = get_state(request)
    matter = get_control_db(request).matter_of_chat(state.chat_identity_key(session_key))
    if matter is None or matter.became:
        return None
    shell = _shell(request, matter.id)
    html = get_templates(request).get_template("partials/matter_body.html").render(shell)
    query = shell["url"].removeprefix("/works/")
    return {
        "html": html,
        "path": shell["url"],
        "stream_url": f"/events{shell['url']}?work={query}&sig={shell['sig']}",
        "title": "Messages · agentdeck",
    }


@router.get("/works/place:{place:path}", response_class=HTMLResponse)
@router.get("/works/matter:{matter}", response_class=HTMLResponse)
async def ticketless_page(request: Request, place: str = "", matter: str = "") -> Response:
    """A conversation or matter in the Work page's own view. It holds no message."""
    db = get_control_db(request)
    if place:
        id = PLACE + place
        if held := db.places_of_matters().get(place):
            return RedirectResponse(work_href(held), status_code=303)
    else:
        id = MATTER + matter
        found = db.matter(id)
        if found is None:
            raise HTTPException(status_code=404, detail="no such matter")
        if found.became:
            return RedirectResponse(work_href(found.became), status_code=303)
    if not get_config(request).messages.socket:
        raise HTTPException(status_code=404, detail="no conversations here")
    return get_templates(request).TemplateResponse(request, "messages.html", _shell(request, id))


async def ticketless_events(request: Request, id: str, sent: str) -> AsyncIterator[str]:
    """Only that something moved since ``sent``, the mark the page was drawn at, for the page to
    read again, and which chat it got."""
    from .routes_works import _open_chat_event

    db, chat = get_control_db(request), _chat(request, id)
    with get_state(request).bus.subscribe(WORK_INPUTS_TOPIC, MESSAGES) as sub:
        while not await request.is_disconnected():
            mark, now = db.messages_mark(), _chat(request, id)
            if now[0] and not chat[0]:
                yield format_sse("work-chat", _open_chat_event(now))
            if mark != sent or now[0] and not chat[0]:
                yield format_sse("work-people", mark)
            sent, chat = mark, now
            try:
                await asyncio.wait_for(sub.get(), timeout=HEARTBEAT_S)
            except TimeoutError:
                yield ": ping\n\n"


@router.get("/events/works/place:{place:path}")
@router.get("/events/works/matter:{matter}")
async def ticketless_stream(
    request: Request, place: str = "", matter: str = "", sig: str = ""
) -> StreamingResponse:
    return StreamingResponse(
        ticketless_events(request, PLACE + place if place else MATTER + matter, sig),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- The owner asks, adds and moves ---


async def _places(request: Request, reader: _Reader) -> list[dict]:
    links = reader.links(get_control_db(request))
    ids = [("id", link.place) for link in links] or [("id", "-")]
    return (await reader.read("places", *ids))["places"]


def _projects(request: Request, places: list[dict]) -> list[str]:
    """The client's own project alone, so that there is nothing to choose (#6498): the only one
    set up for that client, or the one that has most of its connected conversations. Else, also
    for a chat of two clients, all whose agents may read every one of these, the last asked
    first."""
    config, db = get_config(request), get_control_db(request)
    names = [
        repo.repository
        for repo in config.work_controller.repositories
        if new_work_start.controller_repo(config, repo.repository)
        and all(may_read(config.messages.clients_of(repo.repository), one) for one in places)
    ]
    # One that may read every client's messages is no client's own.
    own = {one.lower(): one for one in names if "*" not in config.messages.clients_of(one)}
    held = Counter(one for one in db.linked_repositories() if one in own)
    main = [own[one] for one, count in held.items() if count * 2 > held.total()]
    if len(clients_in(*places)) == 1 and (len(own) == 1 or main):
        return main or list(own.values())
    last = db.asked_projects()
    return sorted(names, key=lambda name: last.index(name) if name in last else len(last))


async def _agent_side(request: Request, reader: _Reader, note: str = "", asked: str = ""):
    db = get_control_db(request)
    matter = db.matter(reader.id)
    key, chat_url = _chat(request, reader.id)
    if matter is not None and matter.wanted and not matter.became:
        # Filed and linked, but cut off before the conversations moved.
        done = controller_store(request).new_work(matter.press)
        if done is not None and done.outcome == "done" and done.result.get("issue"):
            matter = _became(request, matter, str(done.result["issue"]))
    if matter is not None and matter.became:
        return _go(work_href(matter.became))
    try:
        places = await _places(request, reader)
    except Unavailable:
        return _away(request, reader, note, "agent")
    overview = getattr(getattr(request.app.state, "work_overview", None), "overview", None)
    cards = overview.cards if overview else ()
    alone = reader.id.startswith(PLACE)
    return _page(
        request,
        reader,
        "agent",
        matter=matter,
        chat_key=key,
        chat_url=chat_url,
        projects=_projects(request, places) if places else [],
        asked=asked or (matter.asked if matter else ""),
        ask_key=f"ask-{matter.press if matter else ''}",
        works=[(c.source_label, c.title) for c in cards],
        named=next((c for c in cards if matter and c.work_id == matter.named), None),
        held=db.works_of_place(reader.id.removeprefix(PLACE)) if alone else [],
        work_name=_work_names(request),
        href=work_href,
        note=note,
    )


@router.get("/partials/works/{work_id:path}/threads/agent", response_class=HTMLResponse)
async def agent_side(request: Request, work_id: str) -> Response:
    return await _agent_side(request, _Reader(request, work_id))


async def add_place(request: Request, reader: _Reader, place: dict) -> Response:
    """The owner's "+ Add": it makes a lone conversation a matter first."""
    db = get_control_db(request)
    try:
        if reader.id.startswith(PLACE):
            first = await _places(request, reader)
            if not first:
                raise Refused("this conversation is older than what is kept")
            if not clients_in(first[0], place):
                raise Refused("it is not known to be of the same client")
            matter, _new = db.open_matter(first[0])
            db.join_matter(matter, place, OWNER)
            _moved(request)
            return _go(work_href(matter))
        matter = db.matter(reader.id)
        asked = matter.repository if matter and matter.start not in ("", "none") else ""
        if asked and not may_read(get_config(request).messages.clients_of(asked), place):
            raise Refused("its agent's project may not read that conversation")
        db.join_matter(reader.id, place, OWNER)
    except Refused as exc:
        return await _list(request, reader, [], f"Not added: {exc}.")
    _moved(request)
    return await _list(request, reader, [])


@router.post("/works/{work_id:path}/threads/ask", response_class=HTMLResponse)
async def ask_agent(request: Request, work_id: str) -> Response:
    """Start an agent on this matter: one start, however many times it is pressed."""
    _require_origin(request)
    reader = _Reader(request, work_id)
    form = await request.form()
    text = str(form.get("text") or "").strip()
    try:
        places = await _places(request, reader)
    except Unavailable:
        return _away(request, reader, "Nobody was asked.", "agent")
    if not reader.ticketless or not places:
        raise HTTPException(status_code=404, detail="no such conversation")
    url, note = ask_about(request, reader.id, places, text, str(form.get("repository") or ""))
    return _go(url) if url else await _agent_side(request, reader, note, text)


def ask_about(
    request: Request, id: str, places: list[dict], text: str, repository: str, order: str = ""
) -> tuple[str, str]:
    """Start the one agent of these conversations: where to look, or why nobody was asked.
    ``order`` goes before the owner's words."""
    from .routes_actions import _reserved_secret_refusal

    db = get_control_db(request)
    if not text or len(text) > MOST:
        return "", f"Write 1 to {MOST} characters."
    if why := _reserved_secret_refusal(text):
        return "", f"{why}."
    projects = _projects(request, places)
    repository = projects[0] if len(projects) == 1 else repository
    if repository not in projects:
        return "", "Pick a project from the list."
    if id.startswith(PLACE):
        try:
            id, _new = db.open_matter(places[0])
        except Refused as exc:
            return "", f"Nobody was asked: {exc}."
        if len(db.work_threads(id)) > 1:  # joined elsewhere meanwhile: look before asking
            return work_href(id), ""
    press = uuid.uuid4().hex
    if not db.ask_matter(id, press, repository, order + text):
        return "", "An agent was asked about this already, so this was not sent. Reload to see it."
    repo, into = new_work_start.controller_repo(get_config(request), repository)
    task = asyncio.get_running_loop().create_task(
        _start(request, repo, into, db.matter(id), [place["id"] for place in places])
    )
    new_work_start._STARTS.add(task)
    task.add_done_callback(new_work_start._STARTS.discard)
    _moved(request)
    return work_href(id), ""


async def _start(request: Request, repo: Any, into: Any, matter: matters.Matter, places: list):
    text = matters.brief(matter, places, matter.asked, MESSAGES_COMMAND)
    try:
        outcome = await new_work_start.start_agent(
            request, repo, into, matter.press, "", brief=text
        )
    except Exception as exc:  # noqa: BLE001 - unknown: kept as may-have-started
        outcome = {"early": "uncertain", "reason": type(exc).__name__}
    db = get_control_db(request)
    db.settle_start(matter.press, outcome["early"], str(outcome.get("reason") or ""))
    get_state(request).bus.publish(WORK_INPUTS_TOPIC)


@router.post("/works/{work_id:path}/threads/work", response_class=HTMLResponse)
async def make_work(request: Request, work_id: str) -> Response:
    """The owner wants a Work of it. Its agent writes the issue; a second press only looks
    whether that issue was filed, and files it if it surely was not."""
    _require_origin(request)
    reader, db = _Reader(request, work_id), get_control_db(request)
    try:
        await reader.read("places", ("id", "-"))
    except Unavailable:
        return _away(request, reader, "Nothing was changed.", "agent")
    matter, note = db.matter(reader.id), ""
    if matter is None or not db.want_work(matter.id):
        note = "Its agent has not started, so ask first."
    elif matter.wanted:
        if controller_store(request).new_work(matter.press) is None:
            note = "The agent has not given the issue's text yet. Its chat says how far it is."
        else:
            note = (await _file(request, matter))[1]
    _moved(request)
    return await _agent_side(request, reader, note)


@router.post("/works/{work_id:path}/threads/move", response_class=HTMLResponse)
async def move_to_work(request: Request, work_id: str) -> Response:
    """Take all of it to a Work that is there already. That Work's agent goes on."""
    from .routes_works import _resolve

    _require_origin(request)
    reader, db = _Reader(request, work_id), get_control_db(request)
    ref, _ = _resolve(str((await request.form()).get("work") or "").strip())
    try:
        places = await _places(request, reader)
    except Unavailable:
        return _away(request, reader, "Nothing was changed.", "agent")
    matter = db.matter(reader.id)
    overview = getattr(getattr(request.app.state, "work_overview", None), "overview", None)
    known = {card.work_id for card in overview.cards} if overview else set()
    clients = get_config(request).messages.clients_of(ref.repository) if ref else []
    if ref is None or ref.work_id not in known:
        note = "That is not a Work on this deck's front page."
    elif not reader.ticketless or not places:
        note = "There is nothing to move."
    elif not all(may_read(clients, place) for place in places):
        note = "That Work's project may not read these messages."
    elif matter and matter.start == "pending":
        note = "The agent is just starting. Try again in a moment."
    elif matter and controller_store(request).new_work(matter.press) is not None:
        note = "Its own issue is being filed. Press Check again first."
    else:
        if matter:
            db.become(matter.id, ref.work_id)
        else:
            one = places[0]
            try:
                db.connect_thread(
                    ThreadLink(ref.work_id, one["id"], one["service"], one["link"], OWNER)
                )
            except Refused:  # a matter took it meanwhile: its page moves all of it
                return _go(work_href(reader.id))
        _moved(request)
        return _go(work_href(ref.work_id))
    return await _agent_side(request, reader, note)


# --- Becoming a Work ---


def _became(request: Request, matter: matters.Matter, issue: str) -> matters.Matter:
    db = get_control_db(request)
    db.become(matter.id, policy.work_id_of(issue))
    _moved(request)
    return db.matter(matter.id)


async def _file(request: Request, matter: matters.Matter) -> tuple[str, str]:
    """File the recorded issue once and make the matter that Work: the issue, and what is
    wrong. New work's own retry looks for the issue first, so a lost answer files no second."""
    outcome, why = await new_work_start.retry(controller_store(request), matter.press)
    if outcome.state != "done":
        return "", f"The issue is not filed: {outcome.text}. Press Check again."
    repository, _, number = outcome.url.split("github.com/", 1)[-1].partition("/issues/")
    _became(request, matter, f"{repository}#{number}")
    return f"{repository}#{number}", f"another agent may run too: {why}" if why else ""


class JoinRequest(BaseModel):
    place: str


class WorkRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=60_000)


def _own_matter(request: Request, session_key: str) -> matters.Matter:
    _account, session, _provider = resolve_current_leg(request, session_key)
    chat_id = get_state(request).chat_identity_key(session.key)
    matter = get_control_db(request).matter_of_chat(chat_id)
    if matter is None:
        raise HTTPException(status_code=404, detail="this chat was not asked about messages")
    return matter


@router.get("/api/sessions/{session_key}/matter")
async def matter_places(request: Request, session_key: str) -> dict:
    """The conversations of the matter this chat was asked about, or of the Work it became."""
    matter = _own_matter(request, session_key)
    links = get_control_db(request).work_threads(matter.became or matter.id)
    return {"work_id": matter.became, "places": [link.place for link in links]}


@router.post("/api/sessions/{session_key}/matter")
async def join_place(request: Request, session_key: str, body: JoinRequest) -> dict:
    """The agent found another conversation about the same matter."""
    matter, config = _own_matter(request, session_key), get_config(request)
    try:
        read = await ask(config.messages.socket, "places", [("id", body.place)])
    except Unavailable as exc:
        raise HTTPException(status_code=503, detail="the messages cannot be read now") from exc
    place = next((one for one in read["places"] if one["id"] == body.place), None)
    if place is None or not may_read(config.messages.clients_of(matter.repository), place):
        raise HTTPException(
            status_code=403, detail="no such conversation among those this chat may read"
        )
    if place["last"]["id"] == TOPIC:
        raise HTTPException(status_code=422, detail="join a thread of this space, not the space")
    try:
        get_control_db(request).join_matter(matter.id, place, "agent")
    except Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _moved(request)
    return await matter_places(request, session_key)


@router.post("/api/sessions/{session_key}/matter/work")
async def matter_work(request: Request, session_key: str, body: WorkRequest) -> dict:
    """The issue's text, for the Work the owner pressed for. Only their press files it."""
    from .routes_works import _new_work_targets

    matter, store = _own_matter(request, session_key), controller_store(request)
    account, _session, _provider = resolve_current_leg(request, session_key)
    if matter.became:
        own = store.new_work(matter.press)
        issue = str(own.result.get("issue") or "") if own and own.outcome == "done" else ""
        if issue and policy.work_id_of(issue) == matter.became:
            return {"work_id": matter.became, "next": "It is a Work already. Go on with it."}
        return {
            "work_id": matter.became,
            "next": "The owner moved these conversations to that Work instead, whose own agent"
            " goes on. File nothing and change nothing. Say so in this chat and end your turn.",
        }
    if not matter.wanted:
        raise HTTPException(status_code=409, detail="the owner has not asked for a Work")
    found = new_work_start.controller_repo(get_config(request), matter.repository)
    target = new_work.target_for(_new_work_targets(request), matter.repository)
    if found is None or target is None:
        raise HTTPException(status_code=409, detail="the deck starts no Works in that project now")
    repo, into = found
    store.note_new_work(  # the first text stands
        matter.press,
        repo.repository,
        {
            "repository": repo.repository,
            "title": body.title.strip(),
            "labels": new_work.labels_for(target, False),
            "assignee": own_assignee(
                repo.repository, getattr(request.app.state, "deck_claims", None)
            ),
            "body": new_work.compose_body(body.body, press=matter.press),
            "early": "started",
            **new_work_start.start_detail(repo, matter.press, account.key),
        },
    )
    issue, wrong = await _file(request, matter)
    if not issue:
        raise HTTPException(status_code=502, detail=f"{wrong} The owner presses it on the page")
    branch = new_work_start.start_detail(repo, matter.press)["branch"]
    return {
        "issue": issue,
        "warning": wrong,
        "next": "You are now this Work's agent and may change code. "
        + first_message(issue, repo, into, branch=branch),
    }
