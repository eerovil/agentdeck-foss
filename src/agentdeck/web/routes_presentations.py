"""Work page presentations. Only the presentation POST, from the button or the
Work's agent, can reserve a turn."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from PIL import Image

from .. import work_presentations
from ..chat_owners import current_leg, owner_of_issue
from ..scheduled_messages import ScheduledMessage
from ..standin import big_choice
from ..state import chat_topic
from ..work import WorkRef
from ..work_controller.policy import needs_press
from ..work_message import message_refusal
from .deps import get_control_db, get_state
from .work_view import _can_send, load_work_detail, other_deck_work

router = APIRouter()


async def _detail(request, ref):
    if ref is None or other_deck_work(request.app, ref) is not None:
        raise HTTPException(404, "Work unavailable on this deck")
    detail = await load_work_detail(request.app, ref, wait_for_issue=False)
    if detail is None:
        raise HTTPException(404, "Work unavailable")
    return detail


@router.post("/api/works/{work_id:path}/presentation")
async def open_presentation(request: Request, work_id: str, heads: dict[str, str]):
    from .routes_actions import _require_same_origin
    from .routes_works import _resolve

    _require_same_origin(request)
    ref, _ = _resolve(work_id)
    detail = await _detail(request, ref)
    card = detail.card
    current = detail.presentation_heads
    state = get_state(request)
    service = request.app.state.scheduled_messages
    message = None
    owner = owner_of_issue(state, ref.repository, ref.number, controller=True)
    if owner and service:
        chat = owner[0]
        leg = current_leg(state, chat)
        batch = "presentation-" + uuid.uuid4().hex
        text = work_presentations.prompt(ref.source_key, batch)
        if leg and _can_send(request.app)(leg.key) and not message_refusal(state, chat, text):
            now = datetime.now(UTC)
            message = ScheduledMessage(batch, chat, text, now, now)
    try:
        rows, queued = await asyncio.to_thread(
            request.app.state.db.open_presentation, ref.work_id, current.items(), message, heads
        )
    except sqlite3.Error as exc:
        raise HTTPException(503, "Unable to open saved presentations. Try again.") from exc
    if queued:
        service.note_stored()
        state.sessions_changed((message.chat_id,))
    items = []
    outputs = {}
    for output in (*card.outputs, *card.earlier_outputs):
        outputs.setdefault(f"{output.repository.lower()}#{output.number}", output)
    for (pull, head), row in zip(current.items(), rows, strict=True):
        output = outputs[pull]
        item = dict(pull=pull, head=head, title=output.title or pull, url=output.url)
        if row:
            section, batch, content, revision = row
            if not head:
                item["historical"] = revision
            item.update(
                section=section, batch=batch, content=json.loads(content) if content else None
            )
        elif not head:
            item["gap"] = "Could not confirm the PR revision. Reopen when it is available."
        elif heads.get(pull) != head:
            item["gap"] = "This PR changed. Reopen to prepare the new revision."
        else:
            item["gap"] = "No available Work agent. Reopen when its chat can take a message."
        items.append(item)
    # Tells the agent whether the owner still has a Merge press to hold back (#6124), by the
    # Controller's rule (``policy.needs_press``).
    pulls = [
        (pull.partition("#")[0], outputs[pull].base if pull in outputs else "")
        for pull in map(str.lower, heads)
    ]
    config = request.app.state.config.work_controller
    press = big_choice(get_control_db(request), ref.work_id, config) or any(
        r.repository.lower() == repo and needs_press(r, base)
        for r in config.repositories
        for repo, base in pulls
    )
    return dict(title=card.title, items=items, merge_press=press)


@router.get("/api/work-presentations/{batch}/brief", response_class=PlainTextResponse)
async def brief(request: Request, batch: str):
    rows = await asyncio.to_thread(request.app.state.db.presentation_batch, batch)
    if not rows:
        raise HTTPException(404, "Unknown presentation")
    detail = await _detail(request, WorkRef.from_work_id(rows[0][-1]))
    current = detail.presentation_heads
    tasks = [
        f"{pull} at {head} — SECTION {section}"
        for section, pull, head, content, *_ in rows
        if not content and current.get(pull) == head
    ]
    return (
        work_presentations.BRIEF
        + "\n"
        + "\n".join(tasks or ["No outstanding confirmed revisions."])
    )


def _png(raw: bytes) -> tuple[bytes, int, int]:
    # Only serve pixels from an actual PNG, never uploaded metadata or executable content.
    try:
        with Image.open(io.BytesIO(raw), formats=["PNG"]) as source:
            if source.width * source.height > 24_000_000:
                raise HTTPException(413, "Crop the screenshot to the changed area")
            pixels = source.convert("RGBA")
            pixels.info.clear()
            out = io.BytesIO()
            pixels.save(out, "PNG")
            return out.getvalue(), pixels.width, pixels.height
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Expected a readable PNG screenshot") from exc


@router.put("/api/work-presentations/{section}")
async def save(request: Request, section: uuid.UUID):
    async with request.form() as form:

        def field(value):
            if not isinstance(value, str) or not value.strip():
                raise HTTPException(422, "Include all four text fields and caption every image")
            return value.strip()

        content = {
            name: field(form.get(name)) for name in ("title", "change", "example", "evidence")
        }
        files = form.getlist("image")
        captions = form.getlist("caption")
        if len(files) != len(captions):
            raise HTTPException(422, "Each image needs a caption")
        if not files:
            content["gap"] = field(form.get("gap"))
        images = []
        total = 0
        shots = []
        for image, caption in zip(files, captions, strict=True):
            if isinstance(image, str) or not image.size or image.size > 12_000_000:
                raise HTTPException(422, "Attach a PNG up to 12 MB")
            png, w, h = await asyncio.to_thread(_png, await image.read())
            total += len(png)
            if total > 48_000_000:
                raise HTTPException(413, "Crop screenshots to fit 48 MB per PR")
            images.append(png)
            shots.append(dict(caption=field(caption), width=w, height=h))
        content["shots"] = shots
    db = request.app.state.db
    accepted = await asyncio.to_thread(db.save_presentation, section.hex, content, images)
    if accepted is None:
        raise HTTPException(404, "Unknown assignment")
    if not accepted:
        raise HTTPException(409, "This section already has a different result")
    get_state(request).bus.publish("presentation:" + section.hex)
    return {"saved": True}


@router.get("/api/work-presentations/{section}/images/{position}")
async def screenshot(request: Request, section: uuid.UUID, position: int):
    png = await asyncio.to_thread(request.app.state.db.presentation_image, section.hex, position)
    if not png:
        raise HTTPException(404, "Screenshot unavailable")
    return Response(png, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})


@router.get("/api/work-presentations/{batch}/events")
async def results(request: Request, batch: str):
    from .routes_sse import HEARTBEAT_S

    db = request.app.state.db
    state = get_state(request)
    rows = await asyncio.to_thread(db.presentation_batch, batch)
    if not rows:
        raise HTTPException(404, "Unknown presentation")
    topics = ["presentation:" + r[0] for r in rows]
    if rows[0][5]:
        topics.append(chat_topic(rows[0][5]))

    async def stream():
        sent = {}
        with state.bus.subscribe(*topics) as sub:
            while True:
                waiting = False
                for section, _, _, content, status, chat, _ in await asyncio.to_thread(
                    db.presentation_batch, batch
                ):
                    leg = current_leg(state, chat) if chat else None
                    link = state.chat_path_for_session(leg.key) if leg else ""
                    if not content and status in ("scheduled", "dispatching", "delivered"):
                        waiting = True
                    value = (content, status, link)
                    if sent.get(section) != value:
                        sent[section] = value
                        data = dict(
                            section=section,
                            status=status,
                            chat=link,
                            content=json.loads(content) if content else None,
                        )
                        yield "data: " + json.dumps(data) + "\n\n"
                if not waiting:
                    return
                while True:
                    try:
                        await asyncio.wait_for(sub.get(), HEARTBEAT_S)
                        break
                    except TimeoutError:
                        yield ": ping\n\n"

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )
