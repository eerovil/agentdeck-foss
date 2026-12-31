"""Chats that must be told something: cut off, lost background work, asked to be woken (#6693).

Each thing that happened is one row in ``core_reasons``, whose id is made of what happened, so
that whoever sees it again adds nothing. They are told in an ordinary message row of the kind
*wake-up*; at most one waits for each chat, and its words are put together from all the open
reasons at the moment it is handed over.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ..saving import ANY_NUMBER, Saver, Statement
from ..worker_limits import EXIT_MEMORY_CAP, MEMORY_ADVICE, MEMORY_STOP
from . import records
from .records import CANCELLED, FORMAT, NOT_KNOWN, NOT_SENT, READ, TAKEN, WAITING, WAKE_UP, Send

CUT, BACKGROUND, ASKED = "cut", "background", "asked"
# How a turn was cut, in a cut's detail.
UPDATE, COMPUTER, DIED = "update", "computer", "died"

STOPPED = "a person stopped the chat"
LOOPED = (
    "The chat stopped again while it answered the message that woke it, so it was not woken"
    " again. It needs a look."
)
QUOTED = "It was quoted in the message that woke the chat."
FOUND = "Its words are in the chat's log, but not its id, so it may have been read."
REPEATED = "It was sent again."
NOT_QUOTED = "The chat's program stopped before it was seen to read this."
WAITING_WORDS = "AgentDeck tells the chat why it stopped, and to go on."


@dataclass(frozen=True)
class Reason:
    id: str
    chat: str
    kind: str
    at: float
    noticed_at: float
    detail: dict[str, Any]


def noticed(
    chat: str, kind: str, what: str, at: float, detail: dict[str, Any], *, looped: bool = False
) -> tuple[Statement, ...]:
    """Remember a reason, and have it told. The second time changes nothing.

    ``looped``: it is not told but shown to the person, who can still send it."""
    now = time.time()
    reason = f"{kind}:{chat}:{what}"
    wake_up = f"wake-up:{reason}"
    fresh = Reason(reason, chat, kind, at, now, detail)
    text = words([fresh], [], 0, late=False) if looped else WAITING_WORDS
    state, why = (NOT_SENT, LOOPED) if looped else (WAITING, "")
    remember = Statement(
        "INSERT OR IGNORE INTO core_reasons (id, chat, kind, at, noticed_at, detail)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (reason, chat, kind, at, now, json.dumps(detail)),
        ANY_NUMBER,
    )
    tell = Statement(
        "INSERT OR IGNORE INTO core_sends (id, chat, sender, kind, text, fingerprint, state,"
        " reason, format, created_at, deadline_at, changed_at)"
        " SELECT ?, ?, 'deck', ?, ?, ?, ?, ?, ?, ?, ?, ?"
        " WHERE EXISTS (SELECT 1 FROM core_reasons WHERE id = ? AND carried_by IS NULL)"
        " AND (? OR NOT EXISTS (SELECT 1 FROM core_sends WHERE chat = ? AND kind = ?"
        " AND state = 'waiting'))",
        (
            wake_up, chat, WAKE_UP, text, records.fingerprint(chat, text), state, why, FORMAT,
            now, now + records.DEADLINE_S[WAKE_UP], now, reason, looped, chat, WAKE_UP,
        ),
        ANY_NUMBER,
    )  # fmt: skip
    if not looped:
        return remember, tell
    shown = Statement(
        "UPDATE core_reasons SET carried_by = ? WHERE id = ? AND carried_by IS NULL",
        (wake_up, reason),
        ANY_NUMBER,
    )
    return remember, tell, shown, give_up_unread(chat)


def give_up_unread(chat: str) -> Statement:
    """What a stopped program had not read, and nobody will tell the chat."""
    return Statement(
        "UPDATE core_sends SET state = ?, reason = ?, changed_at = ?"
        " WHERE chat = ? AND state = ? AND format <= ?",
        (NOT_KNOWN, NOT_QUOTED, time.time(), chat, TAKEN, FORMAT),
        ANY_NUMBER,
    )


def open_reasons(saver: Saver, chat: str) -> list[Reason]:
    rows = saver.read(
        "SELECT id, chat, kind, at, noticed_at, detail FROM core_reasons"
        " WHERE chat = ? AND carried_by IS NULL ORDER BY noticed_at",
        (chat,),
    )
    return [Reason(*row[:5], json.loads(row[5])) for row in rows]


def woken_in_turn(saver: Saver, chat: str, began: float) -> bool:
    """Whether the turn that began then is the answer to a message that woke the chat after a
    cut, with nothing else sent to it since."""
    rows = saver.read(
        "SELECT id, kind, changed_at FROM core_sends WHERE chat = ? AND carried_by IS NULL"
        " AND state IN ('handing over', 'taken', 'read', 'not known')"
        " ORDER BY changed_at DESC, number DESC LIMIT 1",
        (chat,),
    )
    if not rows or rows[0][1] != WAKE_UP or rows[0][2] < began:
        return False
    carried = "SELECT 1 FROM core_reasons WHERE carried_by = ? AND kind = ?"
    return bool(saver.read(carried, (rows[0][0], CUT)))


def was_noticed(saver: Saver, chat: str, kind: str, what: str) -> bool:
    return bool(saver.read("SELECT 1 FROM core_reasons WHERE id = ?", (f"{kind}:{chat}:{what}",)))


def carried(
    wake_up: Send, reasons: Sequence[Reason], quoted: Sequence[Send], counted: Sequence[Send]
) -> list[Statement]:
    """Tie the reasons to the wake-up that tells them, and the messages it quotes or counts."""
    return [
        *(
            Statement(
                "UPDATE core_reasons SET carried_by = ? WHERE id = ? AND carried_by IS NULL",
                (wake_up.id, reason.id),
                1,
            )
            for reason in reasons
        ),
        *(
            Statement(
                "UPDATE core_sends SET carried_by = ? WHERE id = ? AND state = ?",
                (wake_up.id, send.id, TAKEN),
                1,
            )
            for send in quoted
        ),
        *(
            Statement(
                "UPDATE core_sends SET carried_by = ? WHERE id = ? AND state = ?",
                (f"counted:{wake_up.id}", send.id, NOT_KNOWN),
                1,
            )
            for send in counted
        ),
    ]


def dropped(reasons: Sequence[Reason], why: str) -> list[Statement]:
    return [
        Statement("UPDATE core_reasons SET carried_by = ? WHERE id = ?", (why, reason.id), 1)
        for reason in reasons
    ]


def let_go(wake_up: Send) -> tuple[Statement, ...]:
    """It surely was not written: what it told is told again, by it or by a newer one."""
    return (
        Statement(
            "UPDATE core_reasons SET carried_by = NULL WHERE carried_by = ?",
            (wake_up.id,),
            ANY_NUMBER,
        ),
        Statement(
            "UPDATE core_sends SET carried_by = NULL WHERE carried_by IN (?, ?)",
            (wake_up.id, f"counted:{wake_up.id}"),
            ANY_NUMBER,
        ),
        # A newer one that waits already takes its place, as only one may.
        Statement(
            "UPDATE core_sends SET state = CASE WHEN EXISTS (SELECT 1 FROM core_sends o WHERE"
            " o.chat = core_sends.chat AND o.kind = ? AND o.state = ?) THEN ? ELSE ? END,"
            " text = ?, changed_at = ? WHERE id = ? AND state = 'handing over' AND attempt = ?",
            (
                *(WAKE_UP, WAITING, CANCELLED, WAITING, WAITING_WORDS, time.time()),
                *(wake_up.id, wake_up.attempt),
            ),
            1,
        ),
    )


def quoted_not_known(wake_up: Send) -> Statement:
    """What becomes of a wake-up that may be lost becomes of what it quotes."""
    return Statement(
        "UPDATE core_sends SET state = ?, reason = ?, changed_at = ?"
        " WHERE carried_by = ? AND state = ?",
        (NOT_KNOWN, NOT_QUOTED, time.time(), wake_up.id, TAKEN),
        ANY_NUMBER,
    )


def quoted_are_read(wake_up: Send) -> Statement:
    return Statement(
        "UPDATE core_sends SET state = ?, reason = ?, changed_at = ?"
        " WHERE carried_by = ? AND state IN (?, ?)",
        (READ, QUOTED, time.time(), wake_up.id, TAKEN, NOT_KNOWN),
        ANY_NUMBER,
    )


# --- the words ------------------------------------------------------------------


def words(reasons: Sequence[Reason], quoted: Sequence[Send], not_quoted: int, *, late: bool) -> str:
    """One message with everything the chat has to be told. ``late``: it has worked since."""
    parts = []
    if any(reason.kind == ASKED for reason in reasons):
        parts.append(
            "AgentDeck has been restarted and the current version is running. You asked to be"
            " told. Go on with what you were doing before the restart."
        )
    cuts = [reason for reason in reasons if reason.kind == CUT]
    if cuts:
        parts.append(_cut_words(cuts[-1], late=late))
    lost = [reason for reason in reasons if reason.kind == BACKGROUND]
    if lost:
        parts.append(_background_words(lost))
    if any(reason.detail.get("why") == EXIT_MEMORY_CAP for reason in reasons):
        parts.append(f"It stopped because {MEMORY_STOP} From now on, {MEMORY_ADVICE}")
    if quoted or not_quoted:
        parts.append(_quotes(quoted, not_quoted))
    return "\n\n".join(parts)


def _clock(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


def _cut_words(cut: Reason, *, late: bool) -> str:
    how = cut.detail.get("how")
    at = f"At about {_clock(cut.noticed_at)}"
    if how == UPDATE:
        opening = f"{at} an update of AgentDeck stopped your program while you were working."
    elif how == COMPUTER:
        opening = (
            "The computer you run on stopped or was restarted while you were working. This was"
            f" noticed at about {_clock(cut.noticed_at)}."
        )
    else:
        opening = f"{at} your program stopped by itself while you were working."
    truth = (
        " Your turn was cut off by that, and the owner did not do it: an interruption, a"
        " rejected tool use, or a question that looks answered from that time is this cut and"
        " nothing else."
    )
    if late:
        return (
            f"{opening}{truth} This note could not reach you then, and you have worked since."
            " Everything you were sent after it is real. If you already picked the task up"
            " again, go on. Otherwise go on from where it got to: ask again a question you were"
            " waiting on, and check or run again any background command or helper."
        )
    return (
        f"{opening}{truth} Go on from where the task got to. If you were waiting for an answer"
        " to a question, the owner never saw it, so ask it again. If you were waiting for a"
        " background command or helper, check it or run it again."
    )


def _background_words(lost: Sequence[Reason]) -> str:
    died = any(reason.detail.get("died") for reason in lost)
    how = (
        "your program stopped by itself while you rested"
        if died
        else "AgentDeck closed your program, which was resting, to make room for another chat"
    )
    work = [str(item) for reason in lost for item in reason.detail.get("work") or ()]
    lines = "".join(f"\n- {item}" for item in work)
    return (
        f"At about {_clock(lost[-1].at)} {how}. The owner did not do it. This was still running"
        f" in the background and stopped with it:\n{lines}\n\n"
        "Its result is never coming, so do not wait for it. If you still need it, check what it"
        " got done and start it again."
    )


def _quotes(quoted: Sequence[Send], not_quoted: int) -> str:
    parts = []
    if not_quoted:
        parts.append(
            f"{not_quoted} earlier message(s) sent to you before the cut may also have been lost"
            " and cannot be quoted. Tell the owner in your reply that they may have to be sent"
            " again."
        )
    if quoted:
        parts.append(
            f"{len(quoted)} message(s) were sent to you before the cut, and you may not have"
            " seen them. They are quoted here, oldest first. Act on them as if they had just"
            " been sent."
        )
        for number, send in enumerate(quoted, start=1):
            sent = _clock(send.created_at)
            parts.append(f"--- Message {number}, sent {sent} ---\n{send.text}")
        parts.append("--- End of the quoted messages ---")
    return "\n\n".join(parts)
