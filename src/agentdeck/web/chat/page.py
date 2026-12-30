"""The chat page's addresses, and what it is opened with (#6735)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import asdict
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from markupsafe import Markup

from ... import meta_chat
from ...chat_jump import jump_topic
from ...chats import Chats, Kind
from ...composer_phrases import composer_phrases
from ...composer_suggestions import composer_suggestions
from ...core.door import Door
from ...models import Capability
from ...providers import PROVIDERS
from ...saving import NotRead, SaveError, Saver, rings
from ...state import chat_topic
from ..deps import (
    get_config,
    get_db,
    get_state,
    get_templates,
    require_access,
    resolve_session,
)
from ..render import session_labels
from . import attachments, details, questions, sending, starts
from .story import FORM, Senders, Story
from .watch import Gone, Sources, Watch, Watches

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_access)])

router.add_api_route("/sessions/{session_key}/answers", questions.answer, methods=["POST"])

router.add_api_route("/chat/answer-status", questions.lookup, methods=["POST"])

_DOT = '<span class="side-switch-dot" aria-label="new reply"></span>'
_NO_STORE = {"Cache-Control": "no-cache", "Vary": "X-AgentDeck-Session-Navigation"}


class ChatPages:
    """What the page needs from this web program. Nothing is added to the database before the
    new core or the new page is used."""

    def __init__(self, app: Any, door: Door | None) -> None:
        self._app = app
        self.door = door
        self._database = Path(app.state.config.history.db_path).expanduser()
        self.watches = Watches(self._watch)
        app.state.templates.env.globals["answer_boxes"] = lambda session, box: questions.boxes(
            app.state.app_state.chat_identity_key(session), session, box, app.state.control_db
        )

    @cached_property
    def chats(self) -> Chats:
        return Chats(self._database)

    @cached_property
    def senders(self) -> Senders:
        return Senders(Saver(self._database, (FORM,)))

    async def follow(self) -> None:
        """From the core's switch on, until cancelled: who sent each message is kept, page or
        no page, and every open chat hears of what was saved."""
        cleaned, linked = 0.0, 0
        async for _ in rings(self._database, look_every_s=30.0):
            self.watches.saved()
            try:
                await asyncio.to_thread(lambda: self.senders.copy())
                if self.door:
                    linked = await asyncio.to_thread(
                        starts.reconcile, self.door, self.chats, linked
                    )
                if self.door and time.time() - cleaned > 3600:
                    await asyncio.to_thread(attachments.clean, self.door, time.time())
                    cleaned = time.time()

                changed = await asyncio.to_thread(
                    questions.settle, self._app.state.control_db, self.door
                )
                if changed:
                    self._app.state.app_state.sessions_changed(changed)
            except Exception:
                log.exception("who sent the messages was not copied; the next turn does it")

    def _watch(self, chat: str) -> Watch:
        state, door = self._app.state.app_state, self.door

        def find(key: str) -> tuple[Any, Any] | None:
            session = state.sessions.get(key)
            account = session and next(
                (item for item in self._app.state.accounts if item.key == session.account_key), None
            )
            return (account, session) if account else None

        def current() -> str:
            known = state.chat_by_id(chat)
            session = state.current_session_for_chat(known) if known else None
            if session is None:
                raise NotRead("no session of the chat is to be found")
            return session.key

        async def cursor(key: str) -> object:
            found = find(key)
            if found is None:
                return None
            try:
                return await PROVIDERS[found[0].provider_id].transcript_cursor(*found)
            except OSError as exc:
                raise NotRead(str(exc)) from exc

        async def activity(key: str) -> str:
            found = find(key)
            if found is None:
                return ""
            provider = PROVIDERS[found[0].provider_id]
            return await details.activity(self._app.state.templates, provider, *found)

        story = Story(
            self.senders,
            self._app.state.templates,
            PROVIDERS,
            find,
            lambda: session_labels(self._app.state.accounts),
            state.chat_rollover_reasons,
        )
        return Watch(
            story,
            Sources(
                chat=lambda: self.chats.chat(chat),
                current=current,
                panels=lambda key: (
                    details.panels(self._app, chat, state.sessions[key])
                    if key in state.sessions
                    else {"unknown": True}
                ),
                activity=activity,
                cursor=cursor,
                standing=lambda: sending.standing(door, chat) if door else None,
                fates=lambda pressed: sending.fates(door, pressed) if door else {},
            ),
        )


def _pages(request: Request) -> ChatPages:
    return request.app.state.chat_pages


def _chat_of(request: Request, session_key: str) -> str:
    return get_state(request).chat_identity_key(session_key)


async def chat_page(request: Request, session_key: str) -> HTMLResponse:
    from ...work_overview import work_href
    from ..routes_messages import chat_page_matter
    from ..routes_works import chat_page_work_path
    from ..work_view import chat_work_id, note_work_opened

    state = get_state(request)
    _account, session, _provider = resolve_session(request, session_key)
    chat = _chat_of(request, session.key)
    pages = _pages(request)
    table = request.app.state.chat_door.table
    if table and not table.one(chat):
        try:
            await table.open(chat)
        except (NotRead, SaveError):
            log.warning("chat status not available")
    opened = datetime.now(UTC)
    try:
        part, standing = await pages.watches.of(chat).first()
    except NotRead as exc:
        # The stream says so on the page, and brings the lines once they can be read.
        part, standing = None, None
        unread = str(exc)
    else:
        unread = ""
        if standing and standing.session in state.sessions:
            session = state.sessions[standing.session]
        if state.chat_current_session_key(session.key) == session.key:
            state.mark_session_opened(session.key, at=opened)
    work_id = chat_work_id(request.app, chat, wanted=request.query_params.get("work", ""))
    if work_id is not None and part is not None:  # no line was shown: the Work stays new
        await note_work_opened(request.app, work_id, at=opened)
    in_pane = request.query_params.get("pane") == "extra"
    # What a chat without a ticket was asked about stands in the Work's place (#6480).
    matter = None if work_id or in_pane else chat_page_matter(request, session.key)
    config = get_config(request)
    controls = {}
    if standing and standing.session and pages.door and config.inject.enabled:
        controls = await asyncio.to_thread(starts.controls, request, pages, chat, standing.session)
        if key := controls.get("open_side"):
            pane = "?pane=extra" if in_pane else ""
            return RedirectResponse(f"/sessions/{key}{pane}", status_code=303)
    deck = meta_chat.is_deck_chat(state, get_db(request), session.key)
    if deck:  # its first start's "Open it" link lands here (#3403)
        meta_chat.name_deck_chat(state, session.key)
    if deck and not controls.get("writing"):
        controls.setdefault("box_options", {})["deck"] = True
    old = state.chat_session_keys(controls.get("main_key", session.key))[0]
    lines = "".join(
        # Read by reader.js, which knows a line by its name and print.
        f"<!--line {block.name} {block.print} {' '.join(block.sends)}-->{block.html}"
        for block in (part.blocks if part else ())
    )
    response = get_templates(request).TemplateResponse(
        request,
        "chat_page.html",
        {
            "detail_navigation": request.headers.get("x-agentdeck-session-navigation") == "detail",
            "session": state.session_presentation().display(session),
            "chat": chat,
            **controls,
            "is_deck_chat": deck,
            "deck_chat_path": state.chat_path_for_session(session.key) if deck else "",
            "active_session": standing.session if standing else "",
            "old_draft": ""
            if controls.get("writing") == "cut"
            or (controls.get("main_key") and ":side:" not in controls["shelf"])
            else f"/sessions/{old}/"
            + ("side-chat/side-chat" if ":side:" in controls.get("shelf", "") else "inject"),
            "phrases": composer_phrases(get_db(request)),
            "commands": [
                asdict(item)
                for item in await asyncio.to_thread(composer_suggestions, _account, session.cwd)
            ],
            "lines": Markup(lines),
            "more": bool(part and part.more),
            "unread": unread,
            "working": standing.working if standing else None,
            "no_contact": bool(standing and standing.session and standing.working is None),
            "stop_turn": standing.turn if standing else "",
            "can_send": pages.door is not None
            and config.inject.enabled
            and standing is not None
            and bool(standing.session),
            "work_id": work_id,
            "work_path": work_href(work_id) if work_id else matter and matter["path"],
            "page_work": matter,
            "chats_work_path": chat_page_work_path(request.app, work_id)
            if work_id and not in_pane
            else "",
            "seen_now": (work_id,) if work_id is not None and part is not None else (),
            "panels": details.panels(request.app, chat, session),
            **await details.controls(request, _account, session, work_id),
        },
    )
    response.headers.update(_NO_STORE)
    return response


async def _beside(
    request: Request, chat: str, key: str = "", work: str = ""
) -> AsyncIterator[str]:
    """What the page hears from outside the chat: the jump that this chat asks for, a new
    reply in its side chat, and its Work's buttons when they change (#6126). It also listens to
    the chat's own topic, only to be counted: that is how the deck knows that somebody is in the
    chat (``work_view.chat_has_page``, #6956)."""
    from ..routes_sse import format_sse, jump_event
    from ..work_view import WORKS_TOPIC, render_chat_work_actions

    state, saved = get_state(request), await asyncio.to_thread(_pages(request).chats.chat, chat)
    asked = [start.session for start in (saved.starts if saved else ()) if start.kind is Kind.SIDE]
    side = asked[-1] if asked else None
    jump = jump_topic(chat)

    def replied() -> datetime | None:  # a quiet chat's ``last_event_seq`` can be 0
        found = state.sessions.get(side)
        return found.last_message_at if found and found.last_role == "agent" else None

    def buttons() -> str:
        return render_chat_work_actions(get_templates(request), request.app, work, key)

    known = replied() if side else None
    topics = {chat_topic(state.chat_identity_key(side)), chat_topic(side)} if side else set()
    if work:
        topics.add(WORKS_TOPIC)
    # A subscription of its own, never read, so the chat's many events push no jump out.
    with state.bus.subscribe(chat_topic(chat)), state.bus.subscribe(jump, *topics) as heard:
        shown = buttons() if work else ""
        if work:  # what changed while the page was not connected
            yield format_sse("work-actions", shown)
        while True:
            topic, _ = await heard.get()
            if topic == jump:
                yield jump_event(request.app.state.chat_jumps, chat)
            elif topic == WORKS_TOPIC:
                before, shown = shown, buttons()
                if shown != before:
                    yield format_sse("work-actions", shown)
            elif (now := replied()) and now != known:
                yield format_sse("side_reply", _DOT)
                known = now


@router.get("/events/sessions/{session_key}/story")
async def story_events(
    request: Request, session_key: str, work: str = "", sig: str | None = None, chat: bool = False
) -> StreamingResponse:
    """The chat's lines and messages, with the top bar and the open Work's changes."""
    from ..routes_sse import _with_work, topbar_events
    from ..routes_works import chat_work_events

    current = get_state(request).chat_current_session_key(session_key)
    account = current.rpartition(":")[0]
    here = _chat_of(request, session_key)
    stream = _with_work(
        _pages(request).watches.stream(here),
        (await topbar_events(request, usage_of=account)).body_iterator,
    )
    stream = _with_work(stream, _beside(request, here, current, work))
    if work and sig is not None:
        known = "" if request.headers.get("last-event-id") else sig
        stream = _with_work(stream, chat_work_events(request, work, known, name_chat=chat))
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/sessions/{session_key}/story")
async def story_asked(request: Request, session_key: str) -> Response:
    """What the page shows, and what it asks for. The answer comes on its stream."""
    asked = await request.json()
    shown = asked.get("shown")
    presses = (asked.get("presses") or {}).items()
    try:
        page = _pages(request).watches.asked(
            _chat_of(request, session_key),
            str(asked.get("stream", "")),
            None if shown is None else [(str(name), str(print)) for name, print in shown],
            asked.get("earlier"),
            {str(id): float(at) if at else None for id, at in presses},
        )
    except Gone as exc:
        raise HTTPException(status_code=410, detail="connect again") from exc
    if page.receipt and page.receipt[0] == asked.get("receipt"):
        from ..work_view import chat_work_id, note_work_opened

        _, key, timestamp = page.receipt
        state = get_state(request)
        chat = _chat_of(request, session_key)
        if _chat_of(request, key) == chat and state.chat_current_session_key(key) == key:
            at = datetime.fromtimestamp(timestamp, UTC)
            state.mark_session_opened(key, at=at)
            work = asked.get("work")
            if work and chat_work_id(request.app, chat, wanted=work) == work:
                await note_work_opened(request.app, work, at=at)
    return Response(status_code=204)


@router.put("/sessions/{session_key}/uploads/{id}")
async def upload(request: Request, session_key: str, id: str, name: str):
    from ..routes_actions import _require_same_origin

    _require_same_origin(request)
    door, config = _pages(request).door, get_config(request)
    if not door or not config.inject.enabled or not sending._ID.fullmatch(id):
        raise HTTPException(422)
    if session_key != "deck":
        resolve_session(request, session_key)
    return await attachments.upload(request, door, id, name, config.inject.max_file_bytes)


@router.post("/sessions/{session_key}/secret")
@router.post("/sessions/{session_key}/messages")
async def message(request: Request, session_key: str) -> JSONResponse:
    """200: saved, and how it stands. 422: surely not saved by this request, with the reason.
    Anything else leaves it open, and the page asks."""
    from ..routes_actions import _require_same_origin

    _require_same_origin(request)
    asked = await request.json()
    id, text = str(asked.get("id", "")), str(asked.get("text", ""))
    door, config = _pages(request).door, get_config(request)
    ticket = None
    try:
        text, command = sending.split(text, request.url.path.endswith("/secret"))
        if door is None or not config.inject.enabled:
            raise sending.NotTaken("Sending from this page needs the new core.")
        target = str(asked.get("chat", ""))
        signature = sending.signature(asked, text)
        present = await asyncio.to_thread(sending.earlier, door, id, signature)
        if present:
            return JSONResponse({"state": present.state, "reason": present.reason})
        ids = asked.get("files", [])
        if not isinstance(ids, list) or not all(
            isinstance(i, str) and sending._ID.fullmatch(i) for i in ids
        ):
            raise sending.NotTaken("Invalid attachment.")
        if session_key == "deck":
            if command or asked.get("action") != "deck" or target != "deck":
                raise sending.NotTaken("Write a first message without secrets.")
            fate = await asyncio.to_thread(
                starts.first_deck, request, door, id, signature, text, ids
            )
            return JSONResponse({"state": fate.state, "reason": fate.reason, "start": id})
        _account, session, provider = resolve_session(request, session_key)
        chat = _chat_of(request, session.key)
        if target and target != chat:
            raise sending.NotTaken("The chat changed. Open it again before sending.")
        # Navigation can still point at the newest leg after a return to an older
        # account. The core decides which program is actually receiving messages.
        record = await asyncio.to_thread(door.chat, chat)
        if not record or not record.session or record.moving_to:
            raise sending.NotTaken("The chat has no available session.")
        active = f"{record.account}:{record.session}"
        _account, session, provider = resolve_session(request, active)
        if _chat_of(request, active) != chat:
            raise sending.NotTaken("The chat changed. Open it again before sending.")
        if asked.get("deck") and not meta_chat.is_deck_chat(
            get_state(request), get_db(request), active
        ):
            raise sending.NotTaken("The deck chat changed. Open it again.")
        if asked.get("work"):
            await check_work(request, asked, chat, session.key)
        if (
            asked.get("deck")
            and not asked.get("action")
            and not asked.get("handoff")
            and starts.reset(request, session, record)
        ):
            asked.update(
                action="next", source=active, tail=get_state(request).chat_newest_leg_key(active)
            )
        if asked.get("action") and not command:
            fate = await starts.start(
                request, _pages(request), asked, signature, chat, session, text, ids
            )
            if asked["action"] == "next":
                # As today's Continue: words that stood here as a request no longer do, and
                # new ones are the person's answer to this chat.
                get_state(request).withdraw_person_words(session.key)
                if text.strip() and asked.get("deck"):
                    _person_wrote(request, session.key, id, text)
                elif text.strip():
                    get_state(request).note_person_message(session.key)
            return JSONResponse({"state": fate.state, "reason": fate.reason, "start": id})
        from ..routes_pages import _cold_chat

        cold = _cold_chat(request, _account, session, provider)
        if (cold.stamp if cold else None) != asked.get("wake"):
            return JSONResponse(
                {
                    "refused": "The cost of waking this chat changed. Check and press again.",
                    "cold": {"cost": cold.cost, "stamp": cold.stamp} if cold else None,
                },
                status_code=422,
            )
        if asked.get("handoff"):
            if command or text or ids or asked.get("source") != active:
                raise sending.NotTaken("Ask for handoff separately in the current chat.")
            text = starts.handoff(request, session, asked, _account)
        if command:
            if asked.get("action") or not target or asked.get("source", active) != active:
                raise sending.NotTaken("Send secrets only to an existing chat. Nothing was sent.")
            ticket = await sending.issue(session.key, id, command)
        prefix, heard = await asyncio.to_thread(starts.context, request, _pages(request), chat)
        fate, text = await asyncio.to_thread(
            sending.send,
            door,
            id=id,
            chat=chat,
            text=prefix + text,
            signature=signature,
            ids=ids,
            heard=heard,
            session=session.key,
            ticket=ticket,
            config=config.inject,
            refusal=provider.user_message_refusal,
        )
        if text is None:
            return JSONResponse({"state": fate.state, "reason": fate.reason})
    except sending.Conflict as exc:
        return JSONResponse({"conflict": str(exc)}, status_code=422)
    except sending.NotTaken as exc:
        if ticket:
            await sending.revoke(ticket)
        return JSONResponse({"refused": str(exc)}, status_code=422)
    _person_wrote(request, session.key, id, text)
    return JSONResponse({"state": fate.state, "reason": fate.reason})


def _person_wrote(request: Request, key: str, id: str, text: str) -> None:
    """What an accepted message of the person's changes around the chat."""
    state = get_state(request)
    state.person_message_arrived(key, id)
    state.person_message_accepted(key, id, text)
    state.note_boss_turn(key, text)
    state.note_person_message(key)
    request.app.state.assistant.handle_boss_turn(key)


@router.post("/sessions/{session_key}/stop")
async def stop(request: Request, session_key: str) -> JSONResponse:
    """Stop the one turn that the page showed. 409: nothing was stopped, with the reason. It is
    never sent again by itself; the page says so when the answer is lost."""
    from ..routes_actions import _require_same_origin

    _require_same_origin(request)
    door, shown = _pages(request).door, str((await request.json()).get("turn", ""))
    if door is None or not get_config(request).inject.enabled:
        raise HTTPException(503)
    record = await asyncio.to_thread(door.chat, _chat_of(request, session_key))
    if not shown or sending.turn_of(record) != shown or record.moving_to:
        raise HTTPException(409, "The work has changed since. Nothing was stopped.")
    key, _, opened = shown.rpartition("|")
    account, session, provider = resolve_session(request, key)
    if Capability.INTERRUPT not in session.capabilities:
        raise HTTPException(403, "This chat cannot be stopped from here.")
    get_state(request).withdraw_person_words(session.key)
    client = provider.delivery_client(account)
    result = await client.interrupt(session.session_id, turn=float(opened))
    if result.write_uncertain:
        raise HTTPException(504, result.reason)
    if not result.accepted:
        raise HTTPException(409, result.reason or "Nothing was stopped.")
    return JSONResponse({"state": "stopping"})


@router.post("/sessions/{session_key}/messages/{operation}")
async def message_action(request: Request, session_key: str, operation: str) -> JSONResponse:
    from ..routes_actions import _require_same_origin

    _require_same_origin(request)
    door = _pages(request).door
    if door is None or not get_config(request).inject.enabled:
        raise HTTPException(503)
    asked = await request.json()
    chat = "deck" if session_key == "deck" else _chat_of(request, session_key)
    if operation == "status":
        pressed = asked.get("presses", {})
        fates = await asyncio.to_thread(sending.fates, door, pressed)
        rows = (
            (await asyncio.to_thread(sending.standing, door, chat)).rows if chat != "deck" else ()
        )
        news = {"fates": fates, "sends": [asdict(row) for row in rows]}
        if asked.get("tools"):
            news["phrases"] = [asdict(item) for item in composer_phrases(get_db(request))]
            if session_key != "deck":
                account, session, _ = resolve_session(request, session_key)
                items = await asyncio.to_thread(composer_suggestions, account, session.cwd)
                news["commands"] = [asdict(item) for item in items]
        return JSONResponse(news)
    try:
        result = await asyncio.to_thread(
            sending.act,
            door,
            chat,
            operation,
            str(asked.get("id", "")),
            asked.get("seen"),
        )
    except sending.NotTaken as exc:
        return JSONResponse({"refused": str(exc)}, status_code=422)
    if result["state"] == "cancelled":
        await asyncio.to_thread(starts.release, door, _pages(request).chats, result["id"])
    return JSONResponse(result)


async def check_work(request, asked, chat, key):
    from ..routes_works import _answers_shown_question, _resolve, load_work_detail

    ref, _ = _resolve(asked["work"])
    detail = await load_work_detail(request.app, ref) if ref else None
    target = detail and detail.message_target
    if not target or _chat_of(request, target.session_key) != chat:
        raise sending.NotTaken("This Work changed chats. Open it again before sending.")
    if asked.get("question") and not _answers_shown_question(
        detail, {"expect_chat": key, "expect_question": asked["question"]}
    ):
        raise sending.NotTaken("The question changed. Open the row again before answering.")
