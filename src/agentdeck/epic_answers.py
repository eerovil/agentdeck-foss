"""[Help] An epic's chat hears what its parts do, so the owner can run the epic from it (#7058).

A part asking the owner, merging or reopening wakes the chat, once per message id. An
answered question leaves a note, so the chat stops asking it (#7035): the saved answers say
what was settled, whichever way it was answered, and a pending note named after the question
is the record of what an epic was told. All of it was built before, and lost in #5829.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from .chat_owners import current_leg, open_parent, owner_of_issue
from .providers import chat_target_for
from .scheduled_messages import ScheduledMessage
from .step_questions import DISMISSED, FOR_OWNER_NOTE, question_keys
from .work import WorkRef
from .work_message import EPIC_WAKE_TEXT, message_refusal, passable, wake_for_note

#: How long an answer is looked at: a chat or an issue the deck cannot read yet comes back
#: well within it, and it is shorter than a delivered note is kept, so nothing is told twice.
LOOK_BACK = timedelta(hours=1)
#: A Work that finishes this soon after its merge sends only the Controller's own message.
MERGE_SETTLES = timedelta(minutes=1)


def _still_open(app: Any, chat_id: str, key: str) -> bool:
    """Whether the question is, or may be, still in its chat's box: unread is not settled."""
    leg = current_leg(app.state.app_state, chat_id)
    target = chat_target_for(leg, app.state.accounts) if leg is not None else None
    if target is None or target.provider.interactions_unknown(target.account):
        return True
    box = target.provider.pending_interaction(target.account, leg)
    return box is not None and key in question_keys(box).values()


def _main_chat(app: Any, ref: WorkRef, projection: Any) -> str | None:
    """Never a reviewer's, which may have moved last."""
    state = app.state.app_state
    owner = owner_of_issue(state, ref.repository, ref.number, projection, controller=True)
    return owner[0] if owner else None


def _epic_chat(app: Any, part: WorkRef, projection: Any) -> tuple[WorkRef, str] | None:
    """The part's open epic and the epic's chat, when that is not the part's own chat too."""
    parent = open_parent(app.state.issues, part.repository, part.number)
    epic = WorkRef.from_work_id(parent or "")
    chat = _main_chat(app, epic, projection) if epic else None
    return (epic, chat) if chat and chat != _main_chat(app, part, projection) else None


def _epic_of(app: Any, chat_id: str, projection: Any) -> tuple[WorkRef, WorkRef, str] | None:
    """The part this chat works on, its open epic and the epic's chat."""
    for work_id in projection.direct_works_for_chat(chat_id):
        part = WorkRef.from_work_id(work_id)
        if part is None or _main_chat(app, part, projection) != chat_id:
            continue
        if found := _epic_chat(app, part, projection):
            return part, *found
    return None


def _who(source: str, digest: str) -> str:
    if source == "owner_form":
        return "The owner answered"
    if digest.startswith("wc-standin:auto:"):
        return "An AI stand-in, not the owner, answered"
    if digest.startswith("wc-standin:"):
        return "The owner approved an AI stand-in's answer to"
    if digest.startswith("board-answer:"):
        return "A comment on the issue answered"
    return "Someone, the deck does not know who, answered"


def tell_epics(app: Any) -> None:
    """Leave each epic's chat a note of its parts' newly settled questions, and wake it once
    if it may be asking the owner one of them."""
    state, db = app.state.app_state, app.state.control_db
    rows = db.untold_answers(datetime.now(UTC) - LOOK_BACK)
    if not rows:
        return
    projection = state.work_projection()
    last_note = {}
    for note_id, chat_id, key, question, answer, source, digest in rows:
        # The epic's own answer for the owner is no news to it.
        if FOR_OWNER_NOTE in answer or not (found := _epic_of(app, chat_id, projection)):
            continue
        # Every other answer is saved before it is sent, so it may still be refused.
        if source != "owner_form" and _still_open(app, chat_id, key):
            continue
        part, epic, epic_chat = found
        name = f"{part.source_key}, a part of your epic {epic.source_key}"
        if answer == DISMISSED:
            told = f'A question of {name}, was closed without an answer: "{question}".'
        else:
            told = f'{_who(source, digest)} a question of {name}: "{question}" → "{answer}".'
        note = f"{told} Its chat knows, so do not pass this on or ask the owner it again."
        # Words the provider drops would take the owner's next message down with them.
        if message_refusal(state, epic_chat, note):
            note = f"A question of {name}, was settled. Read what was decided in its chat."
        if app.state.pending_events.add(epic_chat, note_id, note):
            last_note[epic_chat] = note_id
    for epic_chat, note_id in last_note.items():
        leg = current_leg(state, epic_chat)
        if leg is None:
            continue
        asked = state.open_question_for(leg.key)
        asking = asked is not None and asked.answered_seq is None
        if asking or state.session_has_a_turn_running(leg.key):
            wake_for_note(app.state.scheduled_messages, note_id, epic_chat, EPIC_WAKE_TEXT)


def _wake(app: Any, message_id: str, chat_id: str, text: str) -> None:
    """Send once: the stored row is the record, so a pass or a restart sends nothing again."""
    messages, now = app.state.scheduled_messages, datetime.now(UTC)
    if not messages.exists(message_id):
        messages.schedule(
            ScheduledMessage(id=message_id, chat_id=chat_id, text=text, due_at=now, created_at=now)
        )


def _answer_steps(asks: str, path: str) -> str:
    if asks == "box":
        return (
            f"Read GET $AGENTDECK_URL/api/works/{path}/question first: if `complete` is true and"
            " it is not listed, it is settled, so say nothing of it. Otherwise ask the owner here,"
            " with any other question listed that you have not asked yet, the choices and your"
            " recommendation. When they have answered here, POST that"
            ' entry\'s `answer_body`, filled in and with "for_owner_by": "<your session key>", to'
            " its `answer_url`. Never pick for them unless they told you to."
        )
    return (
        "It has no question box. Ask the owner here, with your recommendation, and send their"
        f" answer on: POST $AGENTDECK_URL/api/works/{path}/message with"
        ' {"text": "<their answer, said to be theirs>", "from": "<your session key>"}. That'
        " message cannot approve anything: for an approval, send the owner to the part's page."
    )


def _asks_to_tell(app: Any, stop: Any, projection: Any) -> list[tuple[Any, Any, str, str]]:
    """Each question of a stop its epic's chat is told, as ``(question, epic, chat, wake id)``."""
    part = WorkRef.from_work_id(stop.work_id)
    found = _epic_chat(app, part, projection) if part else None
    if found is None or found[1] in stop.chats:
        return []
    epic, chat_id = found
    told = []
    for each in (stop, *stop.also_asking):
        # A question with no name yet would be told again once it has one.
        if not each.asks or not each.question_key:
            continue
        # A box's name lists its questions, each ``<ask>.<number>``, the newest ask first. One
        # wake for that ask, which sends the chat to the whole box: an older ask never told
        # wakes it once the newer one is answered.
        name = each.question_key
        ask = re.sub(r"\.\d+$", "", name.split(",")[0]) if each.asks == "box" else name
        digest = hashlib.sha256(f"{chat_id}\n{stop.work_id}\n{ask}".encode()).hexdigest()
        told.append((each, epic, chat_id, f"epic-wake:asked:{digest[:24]}"))
    return told


def tell_asked(app: Any, stops: Iterable[Any]) -> None:
    """Wake each epic's chat for a question its part asks the owner (``NeedsYouStop``)."""
    state = app.state.app_state
    projection = state.work_projection()
    for first in stops:
        for stop, epic, chat_id, message_id in _asks_to_tell(app, first, projection):
            part = WorkRef.from_work_id(stop.work_id)
            text = (
                f"AgentDeck: {part.source_key} ({passable(state, chat_id, stop.title)}), a part of"
                f" your epic {epic.source_key}, asks the owner:"
                f' "{passable(state, chat_id, stop.reason)}"\n\n'
                "Their phone and top bar leave this to you, so do ask it. "
                + _answer_steps(stop.asks, f"{part.repository}/{part.number}")
            )
            _wake(app, message_id, chat_id, text)


def epic_asks(
    app: Any, stops: Iterable[Any], can_send: Callable[[str], bool], states: Collection[str]
) -> frozenset[str]:
    """The parts whose every question is the epic's chat's to ask now: its wakes are in one of
    ``states`` and it takes messages. Any other part is shown on its own, so none goes unseen."""
    state = app.state.app_state
    projection = state.work_projection()
    messages = app.state.scheduled_messages
    asked = set()
    for stop in stops:
        told = _asks_to_tell(app, stop, projection)
        leg = current_leg(state, told[0][2]) if told else None
        if leg is None or not can_send(leg.key):
            continue
        if all(messages.state_of(name) in states for *_, name in told):
            asked.add(stop.work_id)
    return frozenset(asked)


def tell_moved(app: Any) -> None:
    """Wake each epic's chat for a part that merged and goes on, or was reopened."""
    now = datetime.now(UTC)
    rows = app.state.control_db.part_moves(now - LOOK_BACK, now - MERGE_SETTLES)
    projection = app.state.app_state.work_projection() if rows else None
    for message_id, work_id, pull in rows:
        part = WorkRef.from_work_id(work_id)
        found = _epic_chat(app, part, projection) if part else None
        if found is None:
            continue
        what = f"merged {pull} and its Work goes on" if pull else "was reopened"
        _wake(
            app,
            message_id,
            found[1],
            f"AgentDeck: {part.source_key}, a part of your epic {found[0].source_key}, {what}."
            " Act only if this changes the epic's plan; read the open parts first, as page"
            " `epics` says. Otherwise answer in one line.",
        )
