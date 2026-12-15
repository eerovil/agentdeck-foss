"""An epic's step questions: one place to answer each, with the epic's pick beside it (#4980).

A keeper epic (#4865) runs its steps as child Works. When a step asks the owner a question,
the step owns the question, even when the owner answers it from the epic. The keeper
chat's page shows a panel listing those questions with a link to each (``for_keeper``), drawn
by the deck outside the transcript, so the epic's card never shows a question of its own.
The keeper may save its pick for a question (``question_advice``), shown in the box.

``question_key`` names one asking of one question, so a claim or a pick never moves to
another: a Claude open question's id is unique to its ask and stays while other questions
in the same box come and go; any other box (a Codex request) mints a fresh interaction id
per asking, and its question ids (``q1``) repeat across askings, so the key takes both.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from dataclasses import asdict, dataclass, field
from typing import Any

from .models import InteractionQuestion, PendingInteraction
from .question_answer_store import Advice, Claim

log = logging.getLogger(__name__)


def question_key(interaction: PendingInteraction, question: InteractionQuestion) -> str:
    asking = question.id if interaction.dismissible else f"{interaction.id}\n{question.id}"
    legacy = hashlib.sha256(f"{asking}\n{question.prompt}".encode()).hexdigest()[:24]
    content = json.dumps(asdict(question), sort_keys=True)
    return f"v2:{legacy}:" + hashlib.sha256(content.encode()).hexdigest()[:24]


def question_keys(box: PendingInteraction) -> dict[str, str]:
    return {q.id: question_key(box, q) for q in box.questions}


def answer_digest(values: list[str]) -> str:
    return hashlib.sha256(json.dumps(sorted(values)).encode()).hexdigest()[:24]


def answer_claims(
    interaction: PendingInteraction, answers: dict[str, list[str]]
) -> dict[str, tuple[str, str]]:
    """The claims an answer to a question box makes: question key → (digest, answer text).

    Never a secret's: its value is never written down (#2847), and only the step's own
    chat answers it, so no second place can race it.
    """
    if interaction.kind != "question":
        return {}
    return {
        question_key(interaction, question): (
            answer_digest(answers[question.id]),
            "; ".join(answers[question.id])[:500],
        )
        for question in interaction.questions
        if question.id in answers and not question.secret
    }


# One lock per (chat, question key), held from the claim through the send (#4980): the web
# process is the only one that answers a question box (the answer route and the held-answer
# replay both run in it), so two answers to one question never overlap, and a refused
# attempt can never release a claim another attempt's success stands on.
_locks: dict[tuple[str, str], list] = {}


@dataclass
class Gate:
    """One answer's admission: the first other answer, or the claims this one wrote."""

    db: Any
    chat_id: str
    keys: tuple[tuple[str, str], ...]
    first: Claim | None = None
    written: dict[str, tuple[str, str]] = field(default_factory=dict)
    failed: bool = False

    def release(self) -> None:
        """Drop the claims this answer wrote: nothing reached the agent."""
        if not self.written:
            return
        try:
            self.db.release_answers(self.chat_id, self.written)
        except sqlite3.Error:
            log.warning("question claim release failed", exc_info=True)
        self.written = {}

    def done(self) -> None:
        for key in reversed(self.keys):
            held = _locks.get(key)
            if held is None:
                continue
            held[0].release()
            held[1] -= 1
            if held[1] == 0:
                del _locks[key]


async def admit(db: Any, chat_id: str, claims: dict[str, tuple[str, str]]) -> Gate:
    """Wait for these questions' locks, then claim them; call ``done()`` after the send."""
    gate = Gate(db, chat_id, tuple((chat_id, key) for key in sorted(claims)))
    taken: list[tuple[str, str]] = []
    try:
        for key in gate.keys:
            held = _locks.setdefault(key, [asyncio.Lock(), 0])
            held[1] += 1
            taken.append(key)
            await held[0].acquire()
    except BaseException:
        # Cancelled while waiting: give back the counts, and the locks already held.
        for key in reversed(taken):
            held = _locks[key]
            if held[0].locked() and key != taken[-1]:
                held[0].release()
            held[1] -= 1
            if held[1] == 0:
                del _locks[key]
        raise
    if claims:
        try:
            gate.first, gate.written = db.claim_answers(chat_id, claims)
        except sqlite3.Error:
            gate.failed = True
    return gate


def advice_for(db: Any, chat_id: str, interaction: PendingInteraction | None) -> dict[str, Advice]:
    """The epic's picks for the box's questions, by question id; none on a failed read."""
    if interaction is None or interaction.kind != "question" or db is None:
        return {}
    keys = {question_key(interaction, q): q.id for q in interaction.questions}
    try:
        held = db.question_advice(chat_id, tuple(keys))
    except Exception:  # noqa: BLE001 - a pick unread is a pick not shown
        log.debug("question advice read failed", exc_info=True)
        return {}
    return {keys[key]: advice for key, advice in held.items()}


@dataclass(frozen=True)
class StepQuestion:
    """One open question of an epic's step, as the keeper chat's panel shows it."""

    step: str
    title: str
    href: str
    prompt: str
    target: tuple[str, ...] = ()
    box: PendingInteraction | None = None
    picks: tuple[tuple[str, Advice], ...] = ()
    status_id: str = ""

    @property
    def keys(self):
        return question_keys(self.box) if self.box else {}


def eligible(app, target, box):
    from .work_keeper import _ref, current_leg, issue_open, open_parent, owner_chat

    parent, keeper, child, chat, session = target
    state, issues = app.state.app_state, app.state.issues
    step, epic = _ref(child), _ref(parent)
    return bool(
        step
        and epic
        and issue_open(issues, step)
        and open_parent(issues, step.repository, step.number) == parent
        and owner_chat(state, epic) == keeper
        and owner_chat(state, step) == chat
        and getattr(current_leg(state, chat), "key", None) == session
        and box
        and box.kind == "question"
        and box.questions
        and not any(q.secret for q in box.questions)
    )


def notices(db, target):
    """Newest disposition per question, independent of the provider's open box."""
    seen = set()
    for row in db.epic_answer_rows(target[3]):
        if not row or not row.interaction_answer:
            raise ValueError("unreadable held answer")
        answer = row.interaction_answer
        if answer.epic[:4] != target[:4]:
            continue
        keys = set((answer.keys or {}).values())
        if keys and keys <= seen:
            continue
        seen.update(keys)
        if row.state == "delivered":
            continue
        status = {
            "scheduled": "Queued",
            "dispatching": "Sending",
            "failed": "Delivery failed",
            "cancelled": "Cancelled",
        }.get(row.state)
        if not status or (
            row.state in ("failed", "cancelled")
            and (answer.attempted or row.may_have_reached_the_agent)
        ):
            status = "Delivery unknown"
        yield row.id, f"{status} · {row.created_at:%H:%M UTC}"


SECRET_PROMPT = "a secret answer is needed"


def _waiting_prompt(interaction: Any) -> str:
    """What a step's box that is not a plain question waits for, for the panel's link."""
    what = "a form" if str(interaction.kind).startswith("mcp_") else "your approval"
    named = str(interaction.title or "").strip()
    return f"{what} is needed" + (f": {named}" if named else "")


def for_keeper(app: Any, session: Any, watch=None) -> tuple[StepQuestion, ...]:
    """The open questions of the open parts of every open epic this chat owns (#4980,
    #5092), for the chat's panel. An epic is any Work with sub-issues."""
    from .work_keeper import _ref, issue_open, owner_chat

    state = getattr(app.state, "app_state", None)
    db = getattr(app.state, "db", None)
    accounts = getattr(getattr(app.state, "assistant", None), "accounts", None)
    if state is None or db is None:
        return ()
    chat_id = state.chat_identity_key(session.key)
    projection = state.work_projection()
    out: list[StepQuestion] = []
    issues = getattr(app.state, "issues", None)
    for work_id in projection.direct_works_for_chat(chat_id):
        ref = _ref(work_id)
        if ref is None or owner_chat(state, ref, projection) != chat_id:
            continue
        # Only an open epic: a closed or unread one has no parts to pick for.
        if not issue_open(issues, ref):
            continue
        out.extend(_open_questions(app, state, db, accounts, ref, watch))
    return tuple(out)


def _open_questions(
    app: Any, state: Any, db: Any, accounts: Any, ref: Any, watch
) -> list[StepQuestion]:
    from .providers import chat_target_for
    from .work import WorkRef
    from .work_keeper import held_steps, issue_open, open_parent, owner_chat
    from .work_router import owner_of_issue

    out: list[StepQuestion] = []
    for sub in held_steps(app, ref):
        if str(sub.get("state") or "").lower() == "closed":
            continue
        step = WorkRef(str(sub["repository"]).lower(), int(sub["number"]))
        owner = owner_of_issue(state, step.repository, step.number)
        chat = state.chat_by_id(owner[0]) if owner is not None else None
        leg = state.current_session_for_chat(chat) if chat is not None else None
        leg = leg or (state.sessions.get(owner[0]) if owner is not None else None)
        if leg is None:
            continue
        name = (
            f"#{step.number}"
            if step.repository == ref.repository
            else (f"{step.repository}#{step.number}")
        )
        title = str(sub.get("title") or "")
        href = getattr(leg, "detail_path", "") or f"/sessions/{leg.key}"
        target = (ref.work_id, owner_chat(state, ref), step.work_id, owner[0], leg.key)
        if watch is not None:
            watch.update((owner[0], leg.key))
        try:
            if (
                issue_open(app.state.issues, step)
                and open_parent(app.state.issues, step.repository, step.number) == ref.work_id
            ):
                for row_id, status in notices(db, target):
                    out.append(StepQuestion(name, title, href, status, status_id=row_id))
            child = chat_target_for(leg, accounts or ())
            interaction = child.provider.pending_interaction(child.account, leg) if child else None
            if interaction is None and (
                child is None or child.provider.interactions_unknown(child.account)
            ):
                out.append(StepQuestion(name, title, href, "Couldn’t check questions"))
                continue
        except (sqlite3.Error, ValueError, OSError):
            out.append(StepQuestion(name, title, href, "Couldn’t check questions"))
            continue
        if interaction is not None and interaction.kind == "question":
            if any(q.secret for q in interaction.questions):
                out.append(StepQuestion(name, title, href, SECRET_PROMPT))
            elif eligible(app, target, interaction):
                picks = advice_for(db, state.chat_identity_key(leg.key), interaction)
                out.append(
                    StepQuestion(
                        name, title, href, "", target, interaction, tuple(sorted(picks.items()))
                    )
                )
            else:
                out.append(StepQuestion(name, title, href, "Couldn’t check questions"))
            continue
        if interaction is not None:
            # An approval or a form is answered only in its own chat: the page only links it.
            out.append(StepQuestion(name, title, href, _waiting_prompt(interaction)))
            continue
        parked = state.open_question_for(leg.key)
        text = parked.question.strip() if parked and parked.answered_seq is None else ""
        if text:
            out.append(StepQuestion(name, title, href, text))
    return out


def view_parts(app: Any, session: Any, interaction: PendingInteraction | None, watch=None) -> dict:
    """The chat page's #4980 parts: the epic's picks for this box, and a keeper's panel."""
    state = getattr(app.state, "app_state", None)
    db = getattr(app.state, "db", None)
    chat_id = state.chat_identity_key(session.key) if state is not None else session.key
    return {
        "advice": tuple(sorted(advice_for(db, chat_id, interaction).items())),
        "step_questions": for_keeper(app, session, watch),
    }
