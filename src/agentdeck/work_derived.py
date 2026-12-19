"""Text helpers and constants left from the deck's own Work status (#2895, #5826).

That status was read from the owning chat and the Work's facts; the Work Controller shows a
Work's status now, so only what other code still imports is kept here: how a time, a quoted
sentence and a question read on a status line, the ``parked`` label and how long a message just
handed to a chat counts as its next turn starting.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

#: The issue label an agent puts on a Work a person asked it to leave until they write.
PARKED_LABEL = "parked"

#: How long a message just delivered to the chat counts as its next turn starting (#3084). The
#: turn it starts shows as running a few seconds later, and a fired wake-on is already gone.
HANDOFF_GRACE = timedelta(minutes=2)

#: The longest a quoted last sentence runs before it is cut.
MAX_QUOTE = 140

_SENTENCE_END = re.compile(r"(?<=[.!?])\s|\n")
#: A markdown link, shown as its text alone: a status line is plain words (#2944).
_LINK = re.compile(r"\[([^\]]+)\]\([^)\s]+\)")


def clock(value: datetime | None) -> str:
    """``13:02`` in the deck's local time, ``Oct 11 20:49`` on another day; ``""`` for none."""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    local = value.astimezone()
    if local.date() == datetime.now(local.tzinfo).date():
        return local.strftime("%H:%M")
    return f"{local.strftime('%b')} {local.day} {local.strftime('%H:%M')}"


def first_sentence(text: str) -> str:
    """The first sentence of ``text``, on one line, cut at ``MAX_QUOTE`` characters."""
    text = _LINK.sub(r"\1", (text or "").strip())
    if not text:
        return ""
    head = _SENTENCE_END.split(text, maxsplit=1)[0].strip()
    head = " ".join(head.split())
    if len(head) > MAX_QUOTE:
        head = head[: MAX_QUOTE - 1].rstrip() + "…"
    return head


def _sentences(text: str) -> list[str]:
    text = _LINK.sub(r"\1", (text or "").strip())
    return [" ".join(part.split()) for part in _SENTENCE_END.split(text) if part.strip()]


def _cut(head: str) -> str:
    return head if len(head) <= MAX_QUOTE else head[: MAX_QUOTE - 1].rstrip() + "…"


def question_sentence(text: str) -> str:
    """The question itself: the first sentence that asks one, else the first (#2944).

    A question form often opens with what the agent found ("The alert is real evening load,
    not a broken rule."), which is not what it asks.
    """
    sentences = _sentences(text)
    asked = next((sentence for sentence in sentences if sentence.endswith("?")), "")
    return _cut(asked) if asked else first_sentence(text)
