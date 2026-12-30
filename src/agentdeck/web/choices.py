"""The questions a chat's agent asked and what was chosen, to look through afterwards (#6604).

Nothing is stored for this. The question and its options come from the chat's own
transcript; who answered and why from the records of the answers and of the stand-in.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ..models import AskedQuestion
from ..providers import PROVIDERS
from ..standin import LEFT
from ..step_questions import DISMISSED, FOR_OWNER_NOTE, question_key

OWNER = "You"
STANDIN = "Stand-in"
UNKNOWN = "Not recorded who"
#: How the note starts that the deck adds after an answer the owner spoke (``voice_lines``).
VOICE_NOTE = "\n\n(Voice mode: "
#: The stand-in answers about 20 questions a day (December 2026), so its own list has an end.
SHOWN = 500


@dataclass(frozen=True)
class Choice:
    prompt: str
    at: datetime | None
    #: Each option as (label, description, whether it was chosen).
    options: tuple[tuple[str, str, bool], ...] = ()
    #: The answer in the answerer's own words, where it is no option.
    words: str = ""
    who: str = ""
    #: What became of a question without an answer.
    state: str = ""
    why: str = ""
    #: Why the stand-in left it to the owner.
    left: str = ""
    big: bool = False
    chat_id: str = ""
    work_id: str = ""

    @property
    def answer(self) -> str:
        chosen = [label for label, _, picked in self.options if picked]
        return " · ".join([*chosen, *([self.words] if self.words else [])])


def _picked(options, answer: str):
    """The options with the chosen ones marked, and what of the answer is no option."""
    rest, chosen = answer.strip(), set()
    for label in sorted((label for label, _ in options), key=len, reverse=True):
        found = re.search(rf"(^|; |, | \+ ){re.escape(label)}(?=$|; |, | \+ )", rest)
        if label and found:
            chosen.add(label)
            rest = re.sub(r"^(; |, | \+ )", "", rest[: found.start()] + rest[found.end() :])
    return tuple((label, about, label in chosen) for label, about in options), rest


def _said(answer: str, who: str = UNKNOWN) -> tuple[str, str]:
    """The answer without the deck's note after it, and who gave it: the note tells too."""
    for note, giver in ((FOR_OWNER_NOTE, "The epic's chat, for you"), (VOICE_NOTE, OWNER)):
        if note in answer:
            return answer.partition(note)[0].strip(), giver
    return answer.strip(), who


def _when(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _records(db: Any, chat_id: str | None):
    """The kept answers, the stand-in's sends and what it left; of one chat, or of all."""
    one, args = ("=?", (chat_id,)) if chat_id else (" IS NOT NULL", ())
    claims = db._query_or_raise(
        "SELECT question_key,question,answer,claimed_at,source,answer_digest,chat_id"
        f" FROM question_answer_claims WHERE source != 'pending_form' AND chat_id{one}"
        " ORDER BY claimed_at,rowid",
        args,
    )
    sends = db._query_or_raise(
        "SELECT t.questions,s.payload,s.sent,t.chat,t.work_id,s.operation,t.advice"
        " FROM standin_turns t"
        " JOIN standin_sends s ON s.turn=t.id AND s.previous=t.id"
        f" WHERE s.status!='Refused' AND t.chat{one} ORDER BY s.sent",
        args,
    )
    left = db._query_or_raise(
        "SELECT chat_id,question_key,why,given_at FROM question_advice WHERE work_id=?"
        f" AND chat_id{one}",
        (LEFT, *args),
    )
    return claims, sends, left


def _standin(sends) -> list[Choice]:
    found = []
    for questions, payload, sent, chat, work, operation, advice in sends:
        payload = json.loads(payload)
        automatic = operation.startswith("wc-standin:auto:")
        reasons = json.loads(advice or "null") or [{}] * len(payload["text"])
        for question, text, said in zip(
            json.loads(questions), payload["text"], reasons, strict=False
        ):
            options, words = _picked(
                [(o["label"], o.get("description") or "") for o in question["options"]], text
            )
            found.append(
                Choice(
                    question["prompt"],
                    _when(sent),
                    options,
                    words,
                    STANDIN if automatic else "Stand-in, approved by you",
                    why=said.get("reason") or "",
                    big=bool(payload.get("big")),
                    chat_id=chat,
                    work_id=work,
                )
            )
    return found


def _claimed(claim, options=()) -> Choice:
    """One kept answer, over the question's options where the transcript still has them."""
    _, prompt, answer, at, source, digest, chat = claim
    who = (
        OWNER
        if source == "owner_form"
        else "Answered on the issue"
        if digest.startswith("board-answer:")
        else UNKNOWN
    )
    said, who = _said(answer, who)
    if said == DISMISSED:
        plain = tuple((label, about, False) for label, about in options)
        return Choice(prompt, _when(at), plain, state="Closed without an answer", chat_id=chat)
    marked, words = _picked(options, said)
    return Choice(prompt, _when(at), marked, words, who, chat_id=chat)


def _asked(app: Any, session_key: str) -> list[AskedQuestion]:
    """Every question in the chat's transcripts, oldest first. Reads files."""
    state = app.state.app_state
    accounts = {account.key: account for account in app.state.accounts}
    found = []
    for key in state.chat_session_keys(session_key):
        session = state.sessions.get(key)
        account = accounts.get(session.account_key) if session else None
        if account is not None:
            found += PROVIDERS[account.provider_id].asked_questions(account, session)
    return found


def _chat_choices(app: Any, session_key: str, open_now: dict[tuple[str, str], str]) -> list[Choice]:
    state = app.state.app_state
    chat_id = state.chat_identity_key(session_key)
    claims, sends, left = _records(app.state.control_db, chat_id)
    reasons = {key: why for _, key, why, _ in left}
    waiting = {prompt: key for (chat, key), prompt in open_now.items() if chat == chat_id}
    answered = _standin(sends)
    rows, used, sent = [], set(), set()
    asks = _asked(app, session_key)

    def first(records, prompt, asked_at, until, words, when):
        """The first record of these words made after this asking and before the next one."""
        for number, record in enumerate(records):
            at = when(record)
            if (
                words(record)[:500] == prompt[:500]
                and (asked_at is None or at >= asked_at)
                and (until is None or at < until)
            ):
                return number
        return None

    for number, ask in enumerate(asks):
        until = next((a.at for a in asks[number + 1 :] if a.prompt == ask.prompt), None)
        claim = first(claims, ask.prompt, ask.at, until, lambda c: c[1], lambda c: _when(c[3]))
        own = first(answered, ask.prompt, ask.at, until, lambda c: c.prompt, lambda c: c.at)
        if claim is not None:
            used.add(claim)
        if own is not None:
            sent.add(own)
            row = answered[own]
        elif claim is not None:
            row = _claimed(claims[claim], ask.options)
        elif ask.answer:
            said, who = _said(ask.answer)
            options, words = _picked(ask.options, said)
            row = Choice(ask.prompt, ask.at, options, words, who)
        else:
            plain = tuple((label, about, False) for label, about in ask.options)
            is_open = until is None and ask.prompt in waiting
            state = "Waiting for your answer" if is_open else "No answer recorded"
            row = Choice(ask.prompt, ask.at, plain, state=state)
        key = claims[claim][0] if claim is not None else waiting.get(ask.prompt, "")
        why = reasons.get(key, "")
        rows.append(replace(row, prompt=ask.prompt, left=why))
    # A question the transcript no longer shows still has its kept answer.
    rows += [row for number, row in enumerate(answered) if number not in sent]
    rows += [
        replace(_claimed(claim), left=reasons.get(claim[0], ""))
        for number, claim in enumerate(claims)
        if number not in used and claim[1] and not claim[5].startswith("wc-standin:")
    ]
    return _newest_first(rows)


def _newest_first(rows: list[Choice]) -> list[Choice]:
    start = datetime.min.replace(tzinfo=UTC)
    return sorted(rows, key=lambda row: row.at or start, reverse=True)


def _standin_choices(app: Any, open_now: dict[tuple[str, str], str]) -> list[Choice]:
    """Every question the stand-in answered or left, in all Works."""
    db = app.state.control_db
    claims, sends, left = _records(db, None)
    by_key = {(claim[6], claim[0]): claim for claim in claims}
    rows = _standin(sends)
    for chat, key, why, at in left:
        claim = by_key.get((chat, key))
        if claim is not None:
            rows.append(replace(_claimed(claim), left=why))
        else:
            prompt = open_now.get((chat, key), "")
            state = "Left for you, not answered yet"
            rows.append(Choice(prompt, _when(at), state=state, left=why, chat_id=chat))
    projection = app.state.app_state.work_projection()
    for number, row in enumerate(rows):
        works = () if row.work_id else projection.works_chat_joined(row.chat_id)
        if works:
            rows[number] = replace(row, work_id=works[0].work_id)
    return _newest_first(rows)[:SHOWN]


def _open_now(app: Any) -> dict[tuple[str, str], str]:
    """The words of each question open now, by its chat and key. From memory alone."""
    from .standin import waiting  # it imports the routes, which import this module

    chat_of = app.state.app_state.chat_identity_key
    return {
        (chat_of(session.key), question_key(box, question)): question.prompt
        for session, box in waiting(app)
        for question in box.questions
    }


async def chat_choices(app: Any, session_key: str) -> list[Choice]:
    return await asyncio.to_thread(_chat_choices, app, session_key, _open_now(app))


async def standin_choices(app: Any) -> list[Choice]:
    return await asyncio.to_thread(_standin_choices, app, _open_now(app))
