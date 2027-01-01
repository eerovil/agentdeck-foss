"""[Help] An epic's chat hears that a part's question was answered, and stops asking it (#7035).

The saved answers say what was settled, whichever way it was answered; a pending note named
after the question is the record of what an epic was told. Built for #5753, lost in #5829.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from .chat_owners import current_leg, open_parent, owner_of_issue
from .providers import chat_target_for
from .step_questions import DISMISSED, FOR_OWNER_NOTE, question_keys
from .work import WorkRef
from .work_message import EPIC_WAKE_TEXT, message_refusal, wake_for_note

#: How long an answer is looked at: a chat or an issue the deck cannot read yet comes back
#: well within it, and it is shorter than a delivered note is kept, so nothing is told twice.
LOOK_BACK = timedelta(hours=1)


def _still_open(app: Any, chat_id: str, key: str) -> bool:
    """Whether the question is, or may be, still in its chat's box: unread is not settled."""
    leg = current_leg(app.state.app_state, chat_id)
    target = chat_target_for(leg, app.state.accounts) if leg is not None else None
    if target is None or target.provider.interactions_unknown(target.account):
        return True
    box = target.provider.pending_interaction(target.account, leg)
    return box is not None and key in question_keys(box).values()


def _epic_of(app: Any, chat_id: str, projection: Any) -> tuple[WorkRef, WorkRef, str] | None:
    """The part this chat works on, its open epic and the epic's chat."""
    state = app.state.app_state

    def main_chat(ref: WorkRef) -> str | None:
        """Never a reviewer's, which may have moved last."""
        owner = owner_of_issue(state, ref.repository, ref.number, projection, controller=True)
        return owner[0] if owner else None

    for work_id in projection.direct_works_for_chat(chat_id):
        part = WorkRef.from_work_id(work_id)
        if part is None or main_chat(part) != chat_id:
            continue
        parent = open_parent(app.state.issues, part.repository, part.number)
        epic = WorkRef.from_work_id(parent or "")
        chat = main_chat(epic) if epic else None
        if chat and chat != chat_id:
            return part, epic, chat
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
