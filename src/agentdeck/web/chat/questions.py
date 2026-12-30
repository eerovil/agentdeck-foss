"""One form for one independently answerable request, wherever the person sees it."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass, replace

from fastapi import HTTPException, Request

from ... import step_questions
from ...core import records
from ...core.door import FATES_AT_ONCE, NEVER_SEEN, Refused
from ...models import Capability, PendingInteraction
from ...question_answer_store import NewClaim, reserve_form
from ...saving import NotSaved, Step
from ..deps import get_control_db, get_state, resolve_session
from .sending import _SECRET

CHANGED = "Question changed. Check the new choices."


@dataclass(frozen=True)
class Form:
    chat: str
    key: str
    box: PendingInteraction
    buttons: dict[str, str]
    private: bool
    outcome: str


def forms(chat: str, session: str, box: PendingInteraction | None, db=None):
    if not box:
        return
    parts = [replace(box, questions=(q,)) for q in box.questions] if box.dismissible else [box]
    for part in parts:
        # The enclosing list gets another id when a sibling is answered. Its members have
        # their own request ids. A blocking form, on the other hand, is one indivisible ask.
        asking = (
            (part.kind, part.decisions, step_questions.question_key(part, part.questions[0]))
            if part.dismissible
            else (part.thread_id, part.turn_id, part.id, part.fingerprint())
        )
        key = hashlib.sha256(json.dumps([chat, asking]).encode()).hexdigest()
        if part.kind in ("question", "mcp_form"):
            buttons = {"accept": "Submit answer"}
        else:
            buttons = {"accept": "Allow once", "decline": "Decline", "cancel": "Cancel turn"}
            if part.kind == "classifier_block":
                buttons = {"accept": "Allow once", "decline": "Keep blocked"}
            if part.kind == "mcp_url":
                buttons["accept"] = "Done, continue"
            if "acceptForSession" in part.decisions:
                buttons["acceptForSession"] = "Allow for session"
        if part.decisions:
            buttons = {k: v for k, v in buttons.items() if k in part.decisions}
        if part.dismissible:
            buttons["dismiss:" + part.questions[0].id] = "Dismiss"
        keys = list(step_questions.question_keys(part).values()) + ["request:" + key]
        notice = db.form_outcome(chat, keys) if db else ""
        yield Form(chat, key, part, buttons, any(q.secret for q in part.questions), notice)


def boxes(*asked):
    """The forms as the page draws them: the open questions share one box and one Submit. A
    private one has its own, since it goes another way and is never saved."""
    shared = []
    for form in forms(*asked):
        if form.box.dismissible and not form.private:
            shared.append(form)
        else:
            yield [form]
    if shared:
        yield shared


def read(form, data):
    decision = data.get("decision")
    if not isinstance(decision, str) or decision not in form.buttons:
        raise HTTPException(422, "That decision is not available.")
    if decision != "accept":
        return decision, {}
    answers = {}
    for q in form.box.questions:
        offered = {o.value or o.label for o in q.options}
        picks = data.getlist("pick:" + q.id)
        other = data.get("text:" + q.id, "")
        if not isinstance(other, str) or any(
            not isinstance(p, str) or p not in offered for p in picks
        ):
            raise HTTPException(422, "Check the choices.")
        if other and offered and not q.allow_other:
            raise HTTPException(422, "Only a listed option is allowed.")
        if _SECRET.search(other) or any(_SECRET.search(p) for p in picks):
            raise HTTPException(422, "Use the message box for a secret.")
        if not q.secret:
            other = other.strip()
        if other:
            picks.append(other)
        if not picks and form.box.kind == "mcp_form":
            continue
        if not picks or (not q.multiselect and len(picks) > 1):
            raise HTTPException(422, "Give an answer for each question.")
        answers[q.id] = picks
    return decision, answers


async def answer(request: Request, session_key: str):
    from ..routes_actions import _require_same_origin

    _require_same_origin(request)
    data = await request.form()
    press = press_id(data)
    state = get_state(request)
    door = request.app.state.chat_pages.door
    if not door or not request.app.state.config.inject.enabled:
        raise HTTPException(409, "This page needs the new core to answer.")
    target = tuple(data.getlist("step"))
    keys = sorted(set(data.getlist("key")))
    several = len(keys) > 1
    db = get_control_db(request)
    # Bind the saved operation to the displayed target, even after it moves.
    binding = json.dumps([session_key, target, keys if several else data.get("key")])
    # The original leg is needed to retire failed epic notices after a restart.
    label = json.dumps([session_key, hashlib.sha256(binding.encode()).hexdigest()])

    async def pressed_before():
        saved = await asyncio.to_thread(door.send_of, press)
        if not saved:
            return None
        original = json.loads(saved.options or "{}")
        supplied = {}
        if data.get("decision") == "accept":
            for name in data:
                if name.startswith("pick:"):
                    supplied[name[5:]] = data.getlist(name)
            for name, value in data.multi_items():
                if name.startswith("text:") and isinstance(value, str) and value.strip():
                    supplied.setdefault(name[5:], []).append(value.strip())
        given = original.get("answers", {})
        # One press for several questions was saved without those answered elsewhere.
        same = given.items() <= supplied.items() if several else given == supplied
        if saved.text != label or original.get("decision") != data.get("decision") or not same:
            raise HTTPException(409, "This press was used for a different answer.")
        return await outcome(
            request, press, (await asyncio.to_thread(door.fates, {press: None}))[press]
        )

    if earlier := await pressed_before():
        return earlier
    chat = state.chat_identity_key(session_key)

    def current():
        account, session, provider = resolve_session(request, session_key)
        box = provider.pending_interaction(account, session)
        if (
            session.key != session_key
            or not box
            or (
                Capability.INTERACT not in session.capabilities
                and not provider.runtime_unreachable(account, session)
            )
        ):
            raise HTTPException(409, "Question ended or chat changed.")
        if target and (
            len(target) != 5
            or target[-1] != session_key
            or not step_questions.eligible(request.app, target, box)
        ):
            raise HTTPException(409, "Step changed. Open the step to check.")
        shown = {form.key: form for form in forms(chat, session_key, box, db if several else None)}
        found = [shown[key] for key in keys if key in shown]
        if several and any(form.private or not form.box.dismissible for form in found):
            raise HTTPException(422, "Answer this question by itself.")
        # One that was answered elsewhere, or is gone, does not take the others with it.
        open_ = [form for form in found if not (several and form.outcome)]
        if not open_:
            raise HTTPException(409, found[0].outcome if found else CHANGED)
        return box, open_

    box, found = current()
    form = found[0]
    if several and data.get("decision") != "accept":
        raise HTTPException(422, "That decision is not available.")
    decision, answers = read(form, data)
    for other in found[1:]:
        answers |= read(other, data)[1]
    if request.app.state.config.inject.too_long(
        "".join(v for group in answers.values() for v in group)
    ):
        raise HTTPException(422, "Answer is too long.")
    dismissed = decision[8:] if decision.startswith("dismiss:") else None

    def claims_of(found):
        one = replace(box, questions=tuple(q for form in found for q in form.box.questions))
        return step_questions.answer_claims(one, answers, session_key, dismissed)

    private = form.private and decision == "accept"
    if form.private:
        # Dismissal competes with the private answer for the very same question.
        # Do not even digest the answers to other parts of a private box.
        claims = {
            key: NewClaim(
                "", "Private answer" if private else form.buttons[decision], "Private question"
            )
            for key in step_questions.question_keys(form.box).values()
        }
    else:
        claims = claims_of(found)
    if not claims:
        claims = {"request:" + form.key: NewClaim("", form.buttons[decision], form.box.title)}
    gate = await step_questions.lock_questions(db, chat, claims)
    try:
        # A concurrent copy may have waited for the first press under the question lock.
        if earlier := await pressed_before():
            return earlier
        while True:
            count = len(found)
            box, found = current()
            if private:
                break
            if several:
                asked = {q.id for form in found for q in form.box.questions}
                answers = {id: said for id, said in answers.items() if id in asked}
                claims = claims_of(found)
            try:
                fate = await asyncio.to_thread(
                    door.answer,
                    press,
                    chat=chat,
                    session_key=session_key,
                    sender="person",
                    question=box.id,
                    answers=answers,
                    decision=decision,
                    text=label,
                    also=reserve_form(chat, press, claims),
                )
                break
            except Refused as exc:
                # Another program answered one of them since the look above: go on without it.
                if several and len(current()[1]) < count:
                    continue
                notice = db.form_outcome(chat, list(claims))
                raise HTTPException(409, notice or str(exc)) from exc
        if private:
            account, session, provider = resolve_session(request, session_key)
            client = getattr(provider, "delivery_client", lambda _: None)(account)
            result = await private_answer(
                client, session.session_id, box, answers, door, db, chat, press, claims
            )
            if result["state"] == records.READ:
                engaged(request, session_key, "Private answer")
                if request.app.state.scheduled_messages.clear_answer_notices(
                    chat, session_key, box, set(answers)
                ):
                    state.sessions_changed((chat,))
            return result
        if fate.state not in (records.NOT_SENT, records.CANCELLED):
            from ..routes_actions import _interaction_answer_text

            engaged(request, session_key, _interaction_answer_text(box, answers))
        return await outcome(request, press, fate)
    finally:
        gate.done()


async def private_answer(client, session, box, answers, door, db, chat, press, claims):
    """Only #6695's private Codex route. The inherited answer would save the password."""
    from ..core_page import CoreCodex

    if (
        not isinstance(client, CoreCodex)
        or "answer" not in CoreCodex.__dict__
        or client.interaction(session) != box
    ):
        raise HTTPException(422, "Private delivery is unavailable. No password was sent.")
    operation = "private:" + press
    try:
        await asyncio.to_thread(
            door.saver.save, Step(reserve_form(chat, operation, claims), durable=True)
        )
    except NotSaved as exc:
        raise HTTPException(
            409, "This question already has an answer or could not be reserved."
        ) from exc
    # Nothing can replace the cached box between this check and the synchronous
    # choice of the private route. The runner checks it again under its lock.
    if client.interaction(session) != box:
        db.settle_form(operation, False)
        raise HTTPException(409, "Question changed.")
    try:
        result = await client.answer(session, box.id, answers=answers, decision="accept")
    except Exception:
        return {"state": records.NOT_KNOWN}
    if result.write_uncertain:
        return {"state": records.NOT_KNOWN}
    db.settle_form(operation, result.accepted)
    return {
        "state": records.READ if result.accepted else records.NOT_SENT,
        "reason": "" if result.accepted else result.reason,
    }


def press_id(data):
    value = data.get("press")
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9-]{32,36}", value):
        raise HTTPException(422, "Missing answer id.")
    return "answer:" + value


def engaged(request, session_key, text):
    state = get_state(request)
    state.withdraw_person_words(session_key)
    if text:
        state.note_boss_turn(session_key, text)
        state.note_person_message(session_key)
        request.app.state.assistant.handle_boss_turn(session_key)


def confirmed(db, door, press, fate):
    """Only the observer that settles the claim retires notices for those exact keys."""
    if fate.state in (records.NOT_SENT, records.CANCELLED):
        db.settle_form(press, False)
    elif fate.state in (records.READ, records.TAKEN):
        keys = db.settle_form(press, True)
        if keys and (send := door.send_of(press)) and send.text and send.text.startswith("["):
            session, _ = json.loads(send.text)
            if db.clear_answer_notices(send.chat, session, keys):
                return send.chat
    return None


async def outcome(request, press, fate):
    changed = await asyncio.to_thread(
        confirmed, get_control_db(request), request.app.state.chat_pages.door, press, fate
    )
    if changed:
        get_state(request).sessions_changed((changed,))
    # Which questions the saved press answers, also for a page that lost the first reply. None:
    # it was never seen, or its words were cleaned away a day later, so nothing tells.
    saved = await asyncio.to_thread(request.app.state.chat_pages.door.send_of, press)
    known = saved and saved.options
    given = list(json.loads(saved.options).get("answers", {})) if known else None
    return {"state": fate.state, "reason": fate.reason, "given": given}


def settle(db, door):
    """Also after a restart, without needing a browser to come back."""
    changed = set()
    pressed = db.pending_forms()
    for start in range(0, len(pressed), FATES_AT_ONCE):
        for press, fate in door.fates(
            dict.fromkeys(pressed[start : start + FATES_AT_ONCE])
        ).items():
            if chat := confirmed(db, door, press, fate):
                changed.add(chat)
    return changed


async def lookup(request: Request):
    from ..routes_actions import _require_same_origin

    _require_same_origin(request)
    data = await request.form()
    press = press_id(data)
    door = request.app.state.chat_pages.door
    if not door:
        raise HTTPException(503, "Cannot check the answer now.")
    try:
        at = min(time.time(), float(data["at"]))
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(422, "Missing press time.") from exc
    fate = (await asyncio.to_thread(door.fates, {press: at}))[press]
    if fate.state == NEVER_SEEN and time.time() - at >= 30:
        fate = await asyncio.to_thread(door.give_up, press)
    return await outcome(request, press, fate)
