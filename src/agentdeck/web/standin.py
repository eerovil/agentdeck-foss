"""Which open questions the stand-in may answer, and the one send of its answer (#6151, #6595)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, replace
from datetime import datetime

from fastapi import HTTPException

from ..models import Capability
from ..providers import PROVIDERS
from ..standin import Changed, Target, available, digest, eligible
from ..step_questions import question_key
from ..work import WorkRef
from .routes_actions import SavedUploads, _answer_interaction, _reject_reserved_secret_command

#: Its folder in ``helpers/`` (#6595).
HELPER_SLUG = "stand-in"


def safe(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty")
    _reject_reserved_secret_command(text, SavedUploads())
    return text.strip()


def waiting(app):
    """Each chat with an open question a reply could be sent to, from memory alone."""
    accounts = {a.key: a for a in app.state.accounts}
    # Not in the pages' order: sorting every chat grows faster than this look (#6911).
    for session in tuple(app.state.app_state.sessions.values()):
        if Capability.INTERACT not in session.capabilities:
            continue
        account = accounts.get(session.account_key)
        if not account:
            continue
        provider = PROVIDERS[account.provider_id]
        if provider.interactions_unknown(account) or provider.runtime_unreachable(account, session):
            continue
        box = provider.live_interaction(account, session)
        if (
            not box
            or box.kind != "question"
            or box.decisions
            or box.command
            or box.url
            or not box.questions
            or not box.id
            or box.id not in (provider.pending_ids(account, session) or ())
            or len({q.id for q in box.questions}) != len(box.questions)
            or any(
                q.secret
                or not q.id.strip()
                or len({o.label.strip() for o in q.options}) != len(q.options)
                for q in box.questions
            )
        ):
            continue
        try:
            for q in box.questions:
                for value in (
                    q.prompt,
                    q.header or None,
                    *[v for o in q.options for v in (o.label, o.value, o.description or None)],
                ):
                    if value is not None:
                        safe(value)
        except (ValueError, HTTPException):
            continue
        yield session, box


def read_works(app):
    """Every start the controller recorded, and the saved Work links, from the database."""
    started = []
    for work, detail, event in app.state.control_db._query_or_raise(
        "SELECT s.work_id,s.detail,(SELECT event FROM work_lifecycle WHERE work_id=s.work_id"
        " ORDER BY seq DESC LIMIT 1) FROM work_lifecycle s WHERE s.event='started'"
    ):
        info = json.loads(detail)
        key = info.get("session_key")
        if key and WorkRef.from_work_id(work):
            started.append((work, key, info.get("chat_id"), event))
    return started, app.state.app_state.work_link_rows()


def targets(app, reads):
    """Match only the live main chat recorded by the controller. Ambiguity means wait."""
    state = app.state.app_state
    started, links = reads
    # Taken here, not in ``read_works``: the map is only good until the next await.
    chats = state.chat_snapshot()
    works = {}
    finished = {}
    for work, leg, saved, event in started:
        for chat in {state.chat_identity_key(leg, chats), saved} - {None, ""}:
            source = finished if event == "completed" else works
            source.setdefault(chat, set()).add(work)
    # A historical binding must not displace a running Work.
    for chat, candidates in finished.items():
        works.setdefault(chat, candidates)
    projection = state.work_projection(chats=chats, links=links)
    for session, box in waiting(app):
        key = session.key
        chat = state.chat_identity_key(key)
        if len(works.get(chat, ())) != 1 or state.chat_reachable_leg_key(key) != key:
            continue
        joined = {ref.work_id for ref in projection.works_chat_joined(chat)}
        if joined - works[chat]:
            continue
        for group in [(q,) for q in box.questions] if box.dismissible else [box.questions]:
            keys = tuple(question_key(box, q) for q in group)
            # Independent questions survive a sibling closing. The send itself binds the
            # entire freshly read box at both ends of the runtime socket.
            snapshot = (
                replace(box, questions=group, id=group[0].id, asked_at=0)
                if box.dismissible
                else box
            )
            yield (
                Target(
                    next(iter(works[chat])),
                    chat,
                    key,
                    digest(snapshot),
                    keys,
                    [dict(asdict(q), options=[asdict(o) for o in q.options]) for q in group],
                ),
                box,
            )


def answerable(app, found):
    with app.state.control_db._reading() as c:
        return {
            (t.chat, t.keys): (t, box)
            for t, box in found
            if eligible(c, t.work_id, box.asked_at) and available(c, t.chat, t.keys)
        }


async def live_threaded(app):
    """``(chat, keys) -> (target, box)`` of each question it may answer. Its database reads are
    off the event loop, which every page waits for (#6340)."""
    if next(waiting(app), None) is None:
        return {}
    reads = await asyncio.to_thread(read_works, app)
    found = list(targets(app, reads))
    if not found:
        return {}
    kept = await asyncio.to_thread(answerable, app, found)
    # A question, or the chat's leg or Works, can change during the reads. Its own event
    # brings the next look.
    now = {(t.chat, t.keys): (t, box) for t, box in targets(app, reads)}
    return {key: pair for key, pair in kept.items() if now.get(key) == pair}


#: How long after a question was asked the deck chat hears nothing of it while the stand-in may
#: still answer (#6417). Of 67 questions, 23-27 December 2026, it answered 95 % within 9 s and
#: the slowest in 196 s.
ANSWERING_S = 240.0


def helper_on(app):
    """Whether the stand-in is switched on (#6595)."""
    helpers = getattr(app.state, "helpers", None)
    circles = helpers.circles if helpers else ()
    return any(circle.slug == HELPER_SLUG and circle.on for circle in circles)


async def answering(app, asked, now):
    """``asked`` is the question each chat shows. For each one the stand-in may still answer, or
    has just answered, when it is told anyway (#6417). A chat left out waits for the owner."""
    if not helper_on(app):
        return {}
    db = app.state.control_db
    # An old question needs no reads: there can be many, on every pass of the Works list.
    chats = asked.keys() - {
        app.state.app_state.chat_identity_key(session.key)
        for session, box in waiting(app)
        if box.asked_at and now >= box.asked_at + ANSWERING_S
    }
    if not chats:
        return {}

    def read():
        turns = db._query_or_raise(
            "SELECT g.chat,g.question_key,t.created,s.status,s.sent,t.questions"
            " FROM standin_targets g JOIN standin_turns t ON t.id=g.turn"
            " JOIN standin_sends s ON s.previous=t.id"
            f" WHERE g.chat IN ({','.join('?' * len(chats))})",
            tuple(chats),
        )
        return turns, read_works(app)

    turns, reads = await asyncio.to_thread(read)
    kept, answered = {}, {}
    for chat, key, created, status, sent_at, questions in turns:
        sent = status != "Refused"
        kept[chat, key] = sent, datetime.fromisoformat(created).timestamp()
        prompts = {q["prompt"].strip() for q in json.loads(questions)}
        if sent and asked[chat] in prompts:
            answered[chat] = max(
                answered.get(chat, 0.0), datetime.fromisoformat(sent_at).timestamp()
            )
    boxes = {}
    with db._reading() as c:
        for t, box in targets(app, reads):
            if t.chat in chats:
                sent, created = kept.get((t.chat, t.keys[0]), (False, 0.0))
                may = sent or available(c, t.chat, t.keys)
                may = may and eligible(c, t.work_id, box.asked_at)
                boxes.setdefault(t.chat, []).append(may and (box.asked_at or created))
    # The Works list can still show a question whose box the answer just closed.
    until = {chat: at for chat, at in answered.items() if chat not in boxes}
    until.update((chat, max(times)) for chat, times in boxes.items() if all(times))
    return {chat: at + ANSWERING_S for chat, at in until.items() if now < at + ANSWERING_S}


def owner_away_s(app):
    """How long the owner has not touched the deck. Before any touch, since the deck started."""
    idle = app.state.app_state.operator_presence().idle_for_s
    return asyncio.get_running_loop().time() - app.state.draft_start if idle is None else idle


def approved(t, form):
    answers = {}
    feedback = []
    for i, q in enumerate(t.questions):
        values = [safe(v) for v in form.getlist(f"reply{i}")]
        options = {o["label"]: (o["value"] or o["label"]) for o in q["options"]}
        if (
            not values
            or (not q["multiselect"] and len(values) != 1)
            or len(set(values)) != len(values)
            or (options and not q["allow_other"] and any(v not in options for v in values))
        ):
            raise Changed("Answer each question using the choices shown.")
        answers[q["id"]] = [options.get(v, v) for v in values]
        feedback.append(", ".join(values))
    return answers, feedback


def check_sendable(app, t, answers, note):
    account = next(
        a for a in app.state.accounts if a.key == app.state.app_state.sessions[t.leg].account_key
    )
    provider = PROVIDERS[account.provider_id]
    said = [value for group in answers.values() for value in group]
    if any(provider.user_message_refusal(value) for value in said):
        raise Changed("This provider cannot send that reply.")
    if app.state.config.inject.too_long("".join(said) + "\n\n" + note):
        raise Changed("Answer too long.")


async def send(request, j, op, t, box, answers, note):
    """Send the reserved ``op`` to exactly ``box``. Only a lost answer leaves it unsettled."""
    try:
        await _answer_interaction(
            request,
            t.leg,
            interaction_id=box.id,
            decision=None,
            values=lambda key: answers.get(key, ()),
            exact_box=box,
            board_id=op,
            added_line=note,
        )
    except HTTPException as e:
        if e.status_code != 504:
            j.settle(op, "Refused")
        raise
