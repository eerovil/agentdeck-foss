"""What a Work asks the person now, by question id (#5341): a date set over these questions
(``work_date``, #5766) ends only when a new one comes.

The module and the ``work_hidden`` table are named for Hide (#2238), which #5766 removed.
Nothing reads the plain hides still stored there, the rows with no ``until``.
"""

from __future__ import annotations

from typing import Any

# Give the Work a near date (#5341), offered in a Needs you row opened on the front page.
LATER = "later"


def asked_now(card: Any) -> frozenset[str]:
    """The ids of the questions a Work asks the person now (#5341), each on its own.

    Each open question of its chats (``WorkAttention.question_ids``).
    """
    ids: set[str] = set()
    for item in getattr(card, "attention", ()):
        if item.asks:
            ids.update(item.question_ids)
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
