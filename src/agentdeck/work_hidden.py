"""Hidden Works: the operator's "not now" on a Needs you row (#2238).

Hide is a display preference of this deck and nothing else. It takes a Work out of the front
page's **Needs you** and puts it on the Hidden list (``/works?view=hidden``); the source issue
and every other section are untouched, so a hidden Work that becomes Active or finishes shows
there as usual.

A hide lasts until something new happens on the Work, read from what was marked when it was
hidden and compared on every overview pass:

- **Any new comment on the source issue.** ``comments`` is the issue's comment count from its
  cached record (``kanban._ISSUE_JQ``; the webhook write-through keeps it current on
  ``issue_comment``). A higher count expires the hide; what the comment says is never read.
  A lower count (a deleted comment) lowers the stored baseline, so a comment after it counts.
- **A chat carried on in a finished Work after it was archived** (#2357). Archive on a
  Recently finished row is this same hide; ``continued`` is when a chat moved well after the
  Work finished (``work_overview.continued_at``), and one later than ``hidden_at`` expires it.

- **Its time passing** (Later, #5341). ``until`` is when a put-off ends by itself; the
  overview's refresher wakes then (``soonest_until``), so it comes back on a quiet night too.
- **A new question** (Later, #5341). ``questions`` is the ids of the questions the Work asked
  when it was put off (``asked_now``); a question id not among them brings it back. One that
  leaves (answered) does not.

Missing data never brings a Work back: a record without a count keeps the hide as it is, an
unreadable time or question list compares nothing, and a read with no question known is not
a new question.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

# The Bring back action id; Hide is ``work_attention.HIDE``, offered on every Needs you row.
UNHIDE = "unhide"
# Hide until a time (#5341), offered in a Needs you row opened on the front page.
LATER = "later"


@dataclass(frozen=True)
class HiddenWork:
    """One hidden Work and the marks it was hidden under; ``None`` is "not known then"."""

    work_id: str
    hidden_at: str
    comments: int | None = None
    # Later (#5341): when the hide ends by itself, and the question ids it was put off for.
    until: str | None = None
    questions: frozenset[str] | None = None

    def until_time(self) -> datetime | None:
        """``until`` as an aware moment, or None for a plain Hide or one that cannot be read."""
        return _aware(self.until)


def _aware(value: str | None) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None
    return moment if moment is not None and moment.tzinfo is not None else None


def asked_now(card: Any) -> frozenset[str]:
    """The ids of the questions a Work asks the person now (#5341), each on its own.

    Each open question of its chats (``WorkAttention.question_ids``); the owning chat's box,
    which the Work's status reads whether or not Deckhand has a card for that chat
    (``DerivedStatus.question_ids``, ``QUESTION``); and the Work's own status when its chat's
    last reply ended on a question (``ASKED_IN_CHAT``), known by that chat and the moment its
    turn ended, as a row's reply is bound to it (``routes_works._row_question``).
    """
    from .work_derived import ASKED_IN_CHAT, QUESTION

    ids: set[str] = set()
    for item in getattr(card, "attention", ()):
        if item.asks:
            ids.update(item.question_ids)
    derived = getattr(card, "derived", None)
    owner = getattr(card, "chat_key", "")
    if derived is not None and derived.kind == QUESTION:
        ids.update(getattr(derived, "question_ids", ()))
    if derived is not None and derived.kind == ASKED_IN_CHAT and derived.at is not None and owner:
        ids.add(asked_in_chat_key(owner, derived.at))
    return frozenset(ids)


def box_question_ids(session_key: str, box: Any) -> tuple[str, ...]:
    """Each question a chat's live box asks, by its own id (#5341).

    A box of a chat's open questions taken together (``OPEN_QUESTIONS_PREFIX``) changes its
    id when one is answered, so each of its questions is named by the chat and its own id;
    any other box is one question, named by the box's id.
    """
    from .models import OPEN_QUESTIONS_PREFIX

    key = str(getattr(box, "id", "") or "")
    if key.startswith(OPEN_QUESTIONS_PREFIX):
        return tuple(f"{session_key}:{q.id}" for q in box.questions if q.id)
    return (key,) if key else ()


def asked_in_chat_key(owner: str, at: datetime) -> str:
    """The id of a question the Work's own chat asked in its last reply (#5341)."""
    return f"asked:{owner}:{at.isoformat()}"


def soonest_until(hides: Iterable[HiddenWork], now: datetime) -> datetime | None:
    """When the next put-off among ``hides`` ends, for the refresher's clock (#5341)."""
    return min(
        (moment for item in hides if (moment := item.until_time()) is not None and moment > now),
        default=None,
    )


def issue_comments(record: Any) -> int | None:
    """The source issue's comment count from its cached record, or None when not known."""
    value = record.get("comments") if isinstance(record, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def still_hidden(
    hidden: HiddenWork,
    comments: int | None,
    continued: datetime | None = None,
    *,
    now: datetime | None = None,
    asked: frozenset[str] = frozenset(),
) -> bool:
    """Whether the hide still holds against the Work's current marks.

    ``comments`` is the Work's now (``WorkCard.comments``). A count that is not known keeps
    the hide; so does a count the hide was taken without, since there is nothing to compare
    it against. ``continued`` (#2357) ends it
    when later than ``hidden_at``; an unreadable ``hidden_at`` keeps it. A put-off ends at
    ``until`` (by ``now``), and when ``asked`` has a question it was not put off for.
    """
    until = hidden.until_time()
    if now is not None and until is not None and now >= until:
        return False
    if hidden.questions is not None and asked - hidden.questions:
        return False
    if comments is not None and hidden.comments is not None and comments > hidden.comments:
        return False
    if continued is not None:
        try:
            hidden_at = datetime.fromisoformat(hidden.hidden_at)
        except (TypeError, ValueError):
            hidden_at = None
        if hidden_at is not None and hidden_at.tzinfo is not None and continued > hidden_at:
            return False
    return True
