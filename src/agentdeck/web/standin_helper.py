"""The three commands of the stand-in that is a helper: list, answer, leave (#6595).

What it answers and how is in its own folder (``docs/helpers/stand-in``). Here is only what a
text cannot do: which boxes it may see, one send to one exact box, and the mark that makes the
merge rule wait for the owner.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import replace
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.datastructures import FormData

from ..question_answer_store import Advice
from ..standin import LEFT, Changed, Journal, digest
from ..state import OPERATOR_PRESENCE_IDLE_AFTER_S
from .routes_actions import _require_same_origin
from .standin import approved, check_sendable, live_threaded, owner_away_s, safe, send

router = APIRouter(prefix="/api/standin")
#: The status of a refusal that only means "not while the owner is here": no try is lost.
OWNER_HERE = 423


class Reply(BaseModel):
    id: str
    replies: list[str]
    mark: Literal["small", "bigger", "draft"]
    why: str
    note: str


class Leave(BaseModel):
    id: str
    why: str


async def open_boxes(app):
    """``id -> (box, its targets)`` of each chat's open box, without what is answered or left.
    The id is made from the whole box, so a box that changed has another."""
    chats = {}
    for target, box in (await live_threaded(app)).values():
        chats.setdefault((target.leg, digest(box)), (box, []))[1].append(target)
    return {
        hashlib.sha256("\n".join(key).encode()).hexdigest()[:16]: found
        for key, found in chats.items()
    }


async def _find(request, box_id):
    _require_same_origin(request)
    found = (await open_boxes(request.app)).get(box_id)
    if found is None:
        raise HTTPException(409, "This question is answered, left or changed. List again.")
    return found


@router.get("/questions")
async def questions(request: Request) -> dict:
    """The boxes it may take now, oldest first. Of those in a Work or chat the owner has open,
    only the ids, so that the wake check does not forget them."""
    app = request.app
    rows, viewed = [], []
    found = sorted((await open_boxes(app)).items(), key=lambda item: item[1][0].asked_at)
    for box_id, (box, targets) in found:
        first = targets[0]
        if app.state.app_state.viewing(first.work_id, first.chat):
            viewed.append(box_id)
            continue
        asked = [question for target in targets for question in target.questions]
        ids = {question["id"] for question in asked}
        rows.append(
            {
                "id": box_id,
                "work": first.work_id.removeprefix("github_issue:"),
                "chat": first.leg,
                "asked_min_ago": round((time.time() - box.asked_at) / 60) if box.asked_at else None,
                "questions": asked,
                "also_open": [q.prompt for q in box.questions if q.id not in ids],
            }
        )
    return {"owner_away_min": round(owner_away_s(app) / 60, 1), "boxes": rows, "viewed": viewed}


@router.post("/answer")
async def answer(request: Request, body: Reply) -> dict:
    """Send one answer to one whole box, once."""
    app = request.app
    box, targets = await _find(request, body.id)
    first = targets[0]
    if app.state.app_state.viewing(first.work_id, first.chat):
        raise HTTPException(OWNER_HERE, "The owner has this Work open. It comes back later.")
    if body.mark == "draft" and owner_away_s(app) < OPERATOR_PRESENCE_IDLE_AFTER_S:
        raise HTTPException(OWNER_HERE, "A draft waits until the owner has been away 5 minutes.")
    whole = replace(
        first,
        snapshot=digest(box),
        keys=tuple(key for target in targets for key in target.keys),
        questions=[question for target in targets for question in target.questions],
    )
    if len(body.replies) != len(whole.questions):
        raise HTTPException(422, f"Give {len(whole.questions)} replies, one for each question.")
    form = FormData([(f"reply{number}", reply) for number, reply in enumerate(body.replies)])
    journal = Journal(app.state.control_db)
    try:
        answers, text = approved(whole, form)
        why, note = safe(body.why), safe(body.note)
        check_sendable(app, whole, answers, note)
        payload = dict(
            text=text,
            note=note,
            why=why,
            asked_at=box.asked_at,
            automatic=1,
            big=body.mark != "small",
            draft=body.mark == "draft",
        )
        op = await asyncio.to_thread(journal.answer, whole, payload)
    except Changed as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, "A reply, the reason or the note is empty.") from exc
    await send(request, journal, op, whole, box, answers, note)
    app.state.app_state.bus.publish("standin")
    return {"sent": True}


@router.post("/leave")
async def leave(request: Request, body: Leave) -> dict:
    """Leave the whole box to the owner, with the reason shown in it. It stays open."""
    app = request.app
    _, targets = await _find(request, body.id)
    try:
        why = safe(body.why)
    except ValueError as exc:
        raise HTTPException(422, "Say why it is the owner's and what to check.") from exc
    db = app.state.control_db
    for target in targets:
        for key in target.keys:
            db.put_question_advice(target.chat, key, Advice(LEFT, "", why))
    app.state.app_state.sessions_changed({target.leg for target in targets})
    # The deck chat may tell the owner of it now.
    app.state.app_state.bus.publish("works")
    return {"left": True}
