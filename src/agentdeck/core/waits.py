"""What a chat waits for, in the shape agreed with #6701: one list, worked out from the rows and
the clock each time it is asked. Nothing here is stored, so an end that passed while no runner
ran is still told right."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass

from ..saving import Saver
from . import records, waking
from .records import (
    ANSWER,
    HANDING_OVER,
    MESSAGE,
    NOT_KNOWN,
    NOT_SENT,
    START,
    TAKEN,
    WAITING,
    WAKE_UP,
)

log = logging.getLogger(__name__)

# Who acts next. Another Work is never the core's to tell.
PERSON, AGENT, DECK, PROGRAM = "person", "agent", "deck", "program"
UNREAD, QUESTION, BACKGROUND = "unread", "question", "background"
_WORDS = {
    MESSAGE: "a message to reach the agent",
    ANSWER: "an answer to reach the agent",
    START: "a new session of the chat to start",
    WAKE_UP: "the chat to be woken after it was cut off",
}


@dataclass(frozen=True)
class Wait:
    """``until`` None: no limit. ``who`` and ``kind`` *not known*: the core cannot tell."""

    who: str
    kind: str
    thing: str
    since: float | None
    until: float | None = None
    id: str | None = None


def of_chat(saver: Saver, chat_id: str, now: float | None = None) -> list[Wait]:
    """Empty only when the core knows that the chat waits for nothing."""
    try:
        return list(_waits(saver, chat_id, time.time() if now is None else now))
    except (sqlite3.Error, ValueError):
        log.exception("could not read what chat %s waits for", chat_id)
        return [_unknown("the deck's records cannot be read")]


def _unknown(why: str) -> Wait:
    return Wait(NOT_KNOWN, NOT_KNOWN, why, None)


def _waits(saver: Saver, chat_id: str, now: float) -> Iterator[Wait]:
    chat = records.chat_by_id(saver, chat_id)
    working = chat.working if chat else None
    rows = records.sends(
        saver,
        "chat = ? AND (state IN ('waiting', 'handing over', 'taken', 'not known')"
        " OR (kind = 'wake-up' AND state = 'not sent' AND reason = ?))"
        # A quoted message goes with the wake-up that quotes it.
        " AND (carried_by IS NULL OR state != 'taken')"
        " AND NOT EXISTS (SELECT 1 FROM core_sends again WHERE again.again_of = core_sends.id"
        " AND again.state != 'cancelled') ORDER BY number",
        (chat_id, waking.LOOPED),
    )
    starts = False
    for send in rows:
        if send.state == WAITING and now < send.deadline_at:
            starts |= send.kind == START
            words = _WORDS.get(send.kind, "something to reach the agent")
            yield Wait(DECK, send.kind, words, send.created_at, send.deadline_at, send.id)
        elif send.state == HANDING_OVER:
            starts |= send.kind == START
            words = _WORDS.get(send.kind, "something to reach the agent")
            yield Wait(DECK, send.kind, words, send.created_at, None, send.id)
        elif send.state == TAKEN and send.kind != START:
            ends = send.changed_at + records.NEEDS_YOU_AFTER_S if working is False else None
            if ends is None or now < ends:
                words = "the agent to read a message"
                yield Wait(AGENT, UNREAD, words, send.changed_at, ends, send.id)
            elif send.kind == MESSAGE:
                words = "you: the agent has not read a message"
                yield Wait(PERSON, UNREAD, words, ends, None, send.id)
        elif send.state == NOT_SENT:
            words = "you: it stopped again on the message that woke it"
            yield Wait(PERSON, WAKE_UP, words, send.changed_at, None, send.id)
        elif send.state == NOT_KNOWN and send.kind == MESSAGE:
            # An answer shows at its question, which stays open; only a message can be put away.
            words = "you: it is not known whether a message reached the agent"
            yield Wait(PERSON, NOT_KNOWN, words, send.changed_at, None, send.id)
    if chat is None or working is None:
        if not starts:
            yield _unknown("the deck has no contact with this chat")
        return
    try:
        view = json.loads(chat.view or "{}")
    except ValueError:
        view = None
    if not isinstance(view, dict):
        # A broken snapshot cannot undo what the delivery rows already told us.
        yield _unknown("the chat cannot be read")
        return
    asked = view.get("open_questions") or view.get("pending_interaction")
    if asked or chat.question:
        asked = asked or {}
        yield Wait(
            PERSON, QUESTION, "your answer", asked.get("asked_at") or chat.working_since, None,
            asked.get("id") or chat.question,
        )  # fmt: skip
    if chat.background and not view.get("turn_active"):
        words = f"{chat.background} thing{'s' * (chat.background > 1)} it left running"
        yield Wait(PROGRAM, BACKGROUND, words, chat.last_end_at)
