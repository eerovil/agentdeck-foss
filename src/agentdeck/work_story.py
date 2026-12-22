"""The Work page's story: one status, four milestones, and where a message goes (#2218).

The Work page leads with a few lines an operator reads at a glance — what is happening, what
happens next, whether they have to do anything — and a way to send the Work an instruction
without first picking a chat. Everything here is a *reading* of facts the Work card already
carries (`work_overview.WorkCard`: the Controller's view of a Work it runs, verification
from explicit jobs, workspace from claims or the inspected checkouts). Nothing is stored and
nothing schedules on it: it is presentation, not a second lifecycle.

The tones are deliberately few. Healthy automation — a turn working, a job running — is
``active`` and calm. ``attention`` is reserved for a genuine human dependency (a chat asking
a question); ``problem`` is something that failed or cannot be confirmed; ``done`` is
settled.

Attention keeps its kind (#2224). Only a chat that really asks — a question-style pending
interaction or an unanswered open question — reads as **Needs your answer**, and only a
question in the chat's text, which a message answers, turns the message box into **Answer
question**; an interaction form, an approval or a browser step is settled on the chat's page.
A chat that merely stopped is a chat to look at, not a question.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from . import wayfinder_map, work_date
from .models import question_parts
from .work_hidden import asked_now
from .work_overview import (
    HANDOFF_STATES,
    RECENT_WORK,
    WorkAttention,
    WorkCard,
    WorkChat,
    continued_at,
    job_label,
)

ACTIVE = "active"
ATTENTION = "attention"
PROBLEM = "problem"
DONE = "done"
IDLE = "idle"

# Milestone states. ``waiting`` is "not yet, and nothing is wrong".
STEP_DONE = "done"
STEP_ACTIVE = "active"
STEP_WAITING = "waiting"
STEP_PROBLEM = "problem"
STEP_ATTENTION = "attention"
STEP_IDLE = "idle"

# A text mark for every state, so no state is told by colour alone.
MARKS = {
    STEP_DONE: "✓",
    STEP_ACTIVE: "●",
    STEP_WAITING: "○",
    STEP_PROBLEM: "!",
    STEP_ATTENTION: "!",
    STEP_IDLE: "–",
}

# What kind of human attention the status is about (``WorkStatus.kind``), so the page never
# has to guess a question from "needs a person".
CHAT_QUESTION = "chat_question"
CHAT_STOPPED = "chat_stopped"
# A chat blocked on an approval or a browser step: settled on its own page, not answered.
CHAT_ACTION = "chat_action"
# Auto-merge waits on a required check that never reported (#2275).
MERGE_BLOCKED = "merge_blocked"
# What an automatic wait is on (#2573). Nothing needs a person, but the front page lists these
# Works under Waiting rather than Working now: a job a chat queued, or the deck's own wait.
WAITING_JOB = "waiting_job"
#: A Work a person parked until they write (#4305): it waits, but on them, so the front page
#: lists it under Parked, not Waiting. Its row's status says so, which a folded parent keeps.
PARKED_WAIT = "parked_wait"
_WAITS = frozenset({WAITING_JOB, PARKED_WAIT})
#: A Controller Work whose next step is its agent's while no chat on it runs a turn (#5877):
#: idle, and listed under Waiting rather than Working now; its row keeps the ``Next:`` line.
AGENT_IDLE = "agent_idle"
#: A Controller Work with no decision to show and no chat running a turn (#5883): waiting,
#: never Working.
CONTROLLER_UNKNOWN = "controller_unknown"
# Merged, and the agent checks it live before the Work finishes (#3578): its own front-page
# group.
LIVE_CHECKING = "live_checking"
_LIVE = frozenset({LIVE_CHECKING})
_IDLE_KINDS = _WAITS | {AGENT_IDLE, CONTROLLER_UNKNOWN}
# Live, and only a person can see whether it works (#4210): its own front-page group, outside
# Needs you, whose rows carry Works, close.
AWAITING_TRY = "awaiting_try"
# Ready for merge and handed to a person to test (#5109): its own front-page group (#5225),
# outside Needs you, whose rows carry Merge.
IN_TESTING = "in_testing"
# An open issue no agent works on (#3558): a person starts one or handles it themselves.
NOT_STARTED = "not_started"
# The readings that say only that nothing is going (#2590): a Work Working over one has
# nothing more to say about it.
_TURN_ONLY = frozenset({"Idle"})

# How much of a question the status repeats; the chat has the rest.
_QUESTION_SHOWN = 140

NOTHING_NEEDED = "Nothing needed"


@dataclass(frozen=True)
class Milestone:
    key: str  # implement | review | verify | merge
    label: str
    state: str
    note: str

    @property
    def mark(self) -> str:
        return MARKS.get(self.state, "")


@dataclass(frozen=True)
class WorkStatus:
    """The top of the Work page: one headline and the lines under it."""

    tone: str  # active | attention | problem | done | idle
    headline: str  # a few words, shown in capitals
    summary: str
    detail: str
    next: str  # what the deck waits for, or ""
    you: str  # what the operator has to do
    milestones: tuple[Milestone, ...]
    # The kind of human attention, or of automatic wait (``_WAITS``); "" for neither.
    kind: str = ""
    where: str = ""  # where the operator acts: a chat, a pull request or the issue
    where_href: str = ""
    summary_href: str = ""  # what the summary names, linked: a Ready's review chat (#2992)
    # The Work's date (#5766) holds its open questions, so the page shows none of them, also
    # while something on the Work moves.
    asks_held: bool = False
    # The rest of a long summary after its first sentence, folded behind it (#5899).
    summary_more: str = ""

    @property
    def mark(self) -> str:
        return {ACTIVE: "●", ATTENTION: "!", PROBLEM: "!", DONE: "✓"}.get(self.tone, "–")


_HANDOFF_STATES = HANDOFF_STATES


def waiting_attention(card: WorkCard) -> tuple[WorkAttention, ...]:
    """The Work's Deckhand cards that wait on a person, in their ranked order."""
    return tuple(item for item in card.attention if item.state not in _HANDOFF_STATES)


def _merged(card: WorkCard) -> bool:
    return any(output.state == "merged" for output in card.outputs)


def all_landed(card: WorkCard) -> bool:
    """Something merged and nothing is still open: the merge step has finished (#2316)."""
    return _merged(card) and all(output.settled for output in card.outputs)


def _milestones(card: WorkCard) -> tuple[Milestone, ...]:
    verification = card.verification
    done = card.work_state == "done"

    # Implement: settled once verification exists.
    if done:
        implement = (STEP_DONE, "Done")
    elif verification is not None and verification.status != "earlier":
        implement = (STEP_DONE, "Done")
    elif _busy(card):
        # A turn on the Work is running (#2487).
        implement = (STEP_ACTIVE, "Working")
    else:
        implement = (STEP_IDLE, "Not started")

    # Verify: only the explicit verification jobs speak here (#2148). The final suite runs on
    # the head a review passed (#2253), so a run that no longer covers the checkout is simply
    # not due yet rather than a problem.
    status = verification.status if verification is not None else ""
    if status == "verified" and verification.superseded and verification.tested_at:
        # Green, on a commit GitHub has since moved the pull request past (#2327).
        verify = (STEP_DONE, f"Passed at {verification.tested_at}")
    elif status == "verified":
        verify = (STEP_DONE, "Passed")
    elif status in {"running", "queued"}:
        verify = (STEP_ACTIVE, status.capitalize())
    elif status == "failed" and not verification.superseded:
        # A red run on a head the pull request has moved past falls through to what its
        # current head is waiting on (#2460).
        verify = (STEP_PROBLEM, "Failed")
    elif status == "stale" and not done:
        verify = (STEP_WAITING, "After review")
    elif status in {"stale", "unproven"}:
        verify = (STEP_PROBLEM, status.capitalize())
    elif status == "earlier":
        verify = (STEP_WAITING, "Earlier Run")
    elif status == "failed":
        # Only a red run the pull request has moved past reaches here (#2460).
        at = verification.tested_at
        verify = (STEP_WAITING, f"Failed at {at}" if at else "Failed earlier")
    elif status:
        verify = (STEP_WAITING, status.capitalize())
    else:
        verify = (STEP_IDLE, "Not run")

    if card.chatgpt_reviewed:
        # A review chat on the chat board covered the result (#2411). Its verdict is in the
        # chat, not here, so this says a review ran, never that it passed.
        check = (STEP_DONE, "ChatGPT reviewed")
    else:
        check = (STEP_IDLE, "None") if done else (STEP_IDLE, "Not yet")

    if done or all_landed(card):
        merge = (STEP_DONE, "Merged" if _merged(card) else "Done")
    else:
        merge = (STEP_WAITING, "Waiting")

    return (
        Milestone("implement", "Implement", *implement),
        Milestone("review", "Review", *check),
        Milestone("verify", "Verify", *verify),
        Milestone("merge", "Merge", *merge),
    )


def _short(text: str) -> str:
    # The first paragraph, as the question box shows it in bold: the rest is context (#5755).
    text = " ".join(question_parts(text)[0].split())
    return text if len(text) <= _QUESTION_SHOWN else text[: _QUESTION_SHOWN - 1].rstrip() + "…"


def work_status(card: WorkCard) -> WorkStatus:
    """What the Work is doing, in the order an operator asks: now, next, and me?

    While a chat on the Work is mid-turn, it is Working, whatever else is true (#2590): a
    question or a stopped chat elsewhere on it included. What it
    would otherwise say is in the detail and shows again when the turn ends. Only a finished
    Work is not Working.

    A Work the Work Controller runs reads its view instead (``controller_story``, #5826):
    the page's status box, its category, its buttons and the front page all read this one.

    A Work with a date ahead (#5766) waits until then instead of for the person, unless
    something on it moves by itself or it asks something new.
    """
    story = _status_today(card)
    if not held_by_date(card) or (story.tone == DONE and not card.awaiting_finish):
        return story
    if _moves_by_itself(card, story):
        return replace(story, asks_held=True)
    waiting = WorkStatus(
        tone=ACTIVE,
        headline="Waiting",
        summary=work_date.waiting_text(card.date.until, datetime.now(UTC)),
        detail="",
        next="",
        you=NOTHING_NEEDED,
        milestones=story.milestones,
        kind=PARKED_WAIT,
        where=story.where,
        where_href=story.where_href,
        asks_held=True,
    )
    if not _busy(card) or card.woke_itself:
        return waiting
    # A chat whose question is still open is not busy: this is another one, at work (#2590).
    detail = f"When it finishes: {waiting.summary}."
    return replace(_working(card, waiting), detail=detail, asks_held=True)


def held_by_date(card: WorkCard) -> bool:
    """Whether the Work's date keeps it from the person now: a new question does not wait."""
    return card.date is not None and not card.date.new_question(asked_now(card))


def _moves_by_itself(card: WorkCard, story: WorkStatus) -> bool:
    if story.tone != ACTIVE:
        return False
    # A turn only its own notification opened leaves the wait under it (#2760).
    return not card.woke_itself or _read_status(card).tone == ACTIVE


def _status_today(card: WorkCard) -> WorkStatus:
    """``work_status`` without the Work's date."""
    if card.start_label:
        return _not_started(card)
    if card.controller is not None:
        return controller_story(card)
    story = _read_status(card)
    if story.tone == DONE or not _busy(card):
        return story
    return _working(card, story)


# The Controller's statuses (``work_controller.policy.decide``) that end a Work.
CONTROLLER_DONE = frozenset({"completed"})
# A Controller Work waiting for the owner (#5826): any blocker of its names the owner.
CONTROLLER_OWNER = "controller_owner"
# The Controller's blocker asking the owner to try the change live (``policy.TRY_LIVE``).
TRY_LIVE_CAUSE = "try it live"
# What the owner does on a live try: the page's two buttons (#5899).
TRY_LIVE_YOU = "Try it, then press It works or Doesn't work"
# A first sentence longer than this is cut at a word, the rest folded with the others (#5899).
_FIRST_SENTENCE_MAX = 160
_SENTENCE_END = re.compile(r"(?<!\be\.g)(?<!\bi\.e)[.!?](?=\s)")


def first_sentence(text: str) -> tuple[str, str]:
    """``text`` as (its first sentence, the rest), the rest "" when there is none (#5899).

    A sentence ends at ., ! or ? before a space, not at "e.g." or "i.e."; a version number
    or a file name has no space after its dot. A first sentence over ``_FIRST_SENTENCE_MAX``
    characters is cut at a word, with an ellipsis.
    """
    text = " ".join(text.split())
    found = _SENTENCE_END.search(text)
    head, rest = (text[: found.end()], text[found.end() :].strip()) if found else (text, "")
    if len(head) > _FIRST_SENTENCE_MAX:
        cut = head.rfind(" ", 0, _FIRST_SENTENCE_MAX)
        cut = cut if cut > 0 else _FIRST_SENTENCE_MAX
        return f"{head[:cut].rstrip()}…", text[cut:].strip()
    return head, rest


def blocker_line(blocker: Any) -> str:
    """One Controller blocker in words: its cause and subject, then its next step."""
    shown = blocker.subject if not blocker.subject.startswith("github_issue:") else ""
    subject = f" ({shown})" if "#" in shown else ""
    step = f": {blocker.next_step}" if blocker.next_step else ""
    return f"{blocker.cause}{subject}{step}"


def controller_story(card: WorkCard) -> WorkStatus:
    """A Work the Work Controller runs (#5826): its last decision is the status.

    Nothing here guesses: an unknown decision reads as unknown, never stopped or finished.
    A chat's open question or pending request keeps its own answer path, as on any Work.
    """
    view = card.controller
    status = (view.status or "unknown") if view.known else "status unknown"
    if not view.known or view.status not in CONTROLLER_DONE:
        # Answering a chat does not wait on the Controller, so its question stays while the
        # Controller's own decision is unknown too.
        asked = _read_status(replace(card, work_state=""))
        if asked.kind in {CHAT_QUESTION, CHAT_ACTION}:
            return replace(asked, milestones=(), detail=f"Work Controller: {status}.")
    if not view.known:
        # Unknown is never Working by itself (#5883): only a chat running a turn moves it, so
        # without one the Work waits and leaves the Working list.
        busy = _busy(card)
        return WorkStatus(
            tone=ACTIVE if busy else IDLE,
            headline="Unknown",
            summary=f"Status unknown: {view.why}.",
            detail="",
            next="",
            you=NOTHING_NEEDED,
            milestones=(),
            kind="" if busy else CONTROLLER_UNKNOWN,
        )
    owner = view.owner_blockers
    others = [b for b in view.blockers if b.party != "owner"]
    if owner:
        # Even a completed Work waits on its owner while a blocker names them.
        tone, you, kind = ATTENTION, owner[0].next_step or NOTHING_NEEDED, CONTROLLER_OWNER
    elif view.status in CONTROLLER_DONE:
        tone, you, kind = DONE, NOTHING_NEEDED, ""
    else:
        tone, you, kind = ACTIVE, NOTHING_NEEDED, ""
    lead = view.lead
    summary = f"{blocker_line(lead)}." if lead is not None else f"{status.capitalize()}."
    waiting = others[0] if others and view.status not in CONTROLLER_DONE else None
    headline = status.capitalize()
    more = ""
    if owner and owner[0].cause == TRY_LIVE_CAUSE:
        # The owner's turn to try it (#5899): the headline says so, not the Controller's
        # status, and the agent's note shows once, its first sentence with the rest folded.
        note = owner[0].next_step.strip() or "Try it in the app."
        if note[-1] not in ".!?":
            note = f"{note}."
        headline, you = "Try it live", TRY_LIVE_YOU
        summary, more = first_sentence(note)
    if not owner and waiting and view.has("pull request unreadable", "deck"):
        # A failed read is a deck wait even when another pull has work in progress.
        tone, kind, headline = IDLE, CONTROLLER_UNKNOWN, "Deck can’t read a pull request"
        waiting = None
    if not owner and waiting is not None and waiting.party == "agent" and not _busy(card):
        # The agent's move, and no chat on the Work runs a turn: nothing moves it by itself
        # (#5877), so it is not Working.
        tone, kind, headline = IDLE, AGENT_IDLE, "Waiting for the agent"
    return WorkStatus(
        tone=tone,
        headline=headline,
        summary=summary,
        detail="",
        next=f"{waiting.party}: {waiting.next_step}" if waiting and waiting.next_step else "",
        you=you,
        milestones=(),
        kind=kind,
        summary_more=more,
    )


def _not_started(card: WorkCard) -> WorkStatus:
    """An open issue without its repository's ownership label (#3558): no agent starts on it
    until a person adds the label, here with Start agent, or handles it themselves."""
    return WorkStatus(
        tone=ATTENTION,
        headline="Not started",
        summary="No agent works on this issue.",
        detail=f"It has no {card.start_label} label, so no agent starts on it.",
        next="",
        you="Start an agent, or handle it yourself",
        milestones=(),
        kind=NOT_STARTED,
        where="the issue",
        where_href=card.source_url,
    )


def _nothing_to_merge(card: WorkCard) -> bool:
    """No pull request open or merged in this round, on an issue known open: research, say.

    One that closed unmerged is none: ``outputs`` drops it, or holds it until the open list
    is read again.

    ``issue_title`` is only known for a cached issue, never a pull request's record: closing a
    Work that stands for a pull request would close that pull request.
    """
    none = all(output.state == "closed" for output in card.outputs)
    return none and card.work_state == "open" and bool(card.issue_title)


def close_offered(card: WorkCard) -> bool:
    """Whether a Work in Needs you may be closed here: merges done, or none to make (#4631).

    Its issue is open and no pull request is. Not while a question box waits: closing would
    leave it open, and an open question keeps a Work out of Finished. Nor while any of its chats
    works or its agent waits on its own wake-up or job, nor on a scheduled issue, or one with
    sub-issues, which outlives one merge. Whether it is in Needs you is the caller's to know.
    """
    if card.work_state == "done" or card.finished_at is not None or card.awaiting_finish:
        return False
    if card.scheduled or not (all_landed(card) or _nothing_to_merge(card)):
        return False
    if card.unsettled_registered or card.has_sub_issues or wayfinder_map.is_map(card.labels):
        return False
    return not card.working_count and not any(
        item.interaction for item in waiting_attention(card)
    )


def _working(card: WorkCard, story: WorkStatus) -> WorkStatus:
    """``story`` with a turn running on the Work: Working, and ``story`` in the detail."""
    if story.headline in _TURN_ONLY:
        detail = story.detail
    else:
        said = story.summary.rstrip(" .")
        detail = f"When it finishes: {story.headline}" + (f": {said}" if said else "")
        detail += "" if detail.endswith("…") else "."
        if story.detail:
            detail = f"{detail} {story.detail}"
    summary, where, where_href = _working_chats(card)
    # Nothing asks for a person while the turn runs, the step strip included.
    steps = tuple(
        replace(step, state=STEP_WAITING, note="Waiting")
        if step.state == STEP_ATTENTION
        else step
        for step in story.milestones
    )
    return WorkStatus(
        tone=ACTIVE,
        headline="Working",
        summary=summary,
        detail=detail,
        # No next step, so the front page's row names who is working.
        next="",
        you=NOTHING_NEEDED,
        milestones=steps,
        where=where,
        where_href=where_href,
    )


def _job_line(job: Any, now: datetime | None = None) -> str:
    """A job in a few words (#2573): its label, else its command, cut short, and how long it
    has queued or run, e.g. ``pytest -q · running 6 min``."""
    label = job_label(job.label, None)
    if job.since is None:
        return label
    minutes = max(0, int(((now or datetime.now(UTC)) - job.since).total_seconds() // 60))
    hours, rest = divmod(minutes, 60)
    took = (
        "under a minute" if not minutes
        else f"{minutes} min" if not hours
        else f"{hours} h {rest} min" if rest
        else f"{hours} h"
    )
    return f"{label} · {job.state} {took}"


def _busy(card: WorkCard) -> bool:
    """A turn is running on the Work: a chat on it is thinking (#2590)."""
    return bool(card.working_count)


def _working_chats(card: WorkCard) -> tuple[str, str, str]:
    """The summary naming the Work's working chats, and where the first one is."""
    chats = card.working_chats
    if not chats:
        chats_word = "chat is" if card.working_count == 1 else "chats are"
        return f"{card.working_count} {chats_word} working.", "", ""
    title, where_href = chats[0]
    others = len(chats) - 1
    summary = (
        f"{title} and {others} more {'chat' if others == 1 else 'chats'} are working."
        if others
        else f"{title} is working."
    )
    return summary, title, where_href


def _read_status(card: WorkCard) -> WorkStatus:
    verification = card.verification
    steps = _milestones(card)

    def status(tone: str, headline: str, summary: str, detail: str = "", **fields: str):
        return WorkStatus(
            tone=tone,
            headline=headline,
            summary=summary,
            detail=detail,
            next=fields.get("next", ""),
            you=fields.get("you", NOTHING_NEEDED),
            milestones=steps,
            kind=fields.get("kind", ""),
            where=fields.get("where", ""),
            where_href=fields.get("where_href", ""),
        )

    if card.work_state == "done":
        if card.awaiting_finish and any(output.is_open for output in card.outputs):
            # Another chat closed the issue with a pull request still open (#3187): that pull
            # request's state reads, and the issue's closing is said after it.
            story = _read_status(replace(card, work_state=""))
            return replace(story, summary=story.summary.rstrip(".") + " · issue closed.")
        pulls = ", ".join(
            output.label for output in card.outputs if output.state == "merged"
        )
        detail = f"Merged {pulls}." if pulls else ""
        if card.awaiting_finish:
            # The issue closed; the Work is over only when a person says so (#2510).
            summary = "The issue closed. Finish the Work when you are done with it."
            return status(DONE, "Issue closed", summary, detail, next="", you="Finish it")
        return status(DONE, "Done", "This Work is finished.", detail, next="")
    # Each kind of chat attention is counted on its own and keeps its own action (#2225): a
    # question never stands for an approval or a stopped chat, and the ones that are not the
    # headline still show in the detail line as their own follow-up.
    waiting = waiting_attention(card)
    asking = [item for item in waiting if item.asks]
    acting = [item for item in waiting if item.interaction and not item.asks]
    # A chat that restarts by itself is not a chat for a person to look at.
    stopped = [
        item for item in waiting if not (item.asks or item.interaction or item.recovering)
    ]

    def also(*, acting_from: int = 0, stopped_from: int = 0) -> str:
        """What else waits on a person, each in its own words."""
        parts = []
        if acting[acting_from:]:
            names = ", ".join(item.chat_title for item in acting[acting_from:])
            parts.append(f"Also waiting on its own page: {names}.")
        if stopped[stopped_from:]:
            names = ", ".join(item.chat_title for item in stopped[stopped_from:])
            parts.append(f"Also stopped: {names}.")
        return " ".join(parts)

    if asking:
        # A real question comes first. A question asked through an interaction form is
        # answered on the chat's page; only a question in the chat's text by a message.
        first = asking[0]
        more = len(asking) - 1
        who = first.chat_title + (
            f" (and {more} more {'question' if more == 1 else 'questions'})" if more else ""
        )
        return status(
            ATTENTION,
            "Needs your answer",
            (
                f"{who} asked: {_short(first.question)}"
                if first.question
                else f"{who} is waiting for your answer."
            ),
            also(),
            next="your answer",
            you=(
                "Answer the question"
                if first.answered_by_message
                else "Answer the question on the chat's page"
            ),
            kind=CHAT_QUESTION,
            where=first.chat_title,
            where_href=first.href,
        )
    if acting:
        # An approval or a browser step: a decision the chat's own page takes, not an answer.
        first = acting[0]
        what = _short(first.question) if first.question else "a pending request"
        return status(
            ATTENTION,
            "Chat is waiting on you",
            f"{first.chat_title} is waiting on: {what}",
            also(acting_from=1),
            next="your approval",
            you=(
                "Continue in the browser from the chat's page"
                if first.interaction == "mcp_url"
                else "Approve or decline on the chat's page"
            ),
            kind=CHAT_ACTION,
            where=first.chat_title,
            where_href=first.href,
        )
    if stopped:
        first = stopped[0]
        what = first.state.replace("_", " ")
        return status(
            ATTENTION,
            "Chat needs a look",
            f"{first.chat_title} stopped; it has not asked you anything.",
            " ".join(filter(None, (f"Deckhand says: {what}.", also(stopped_from=1)))),
            you="Look at the chat",
            kind=CHAT_STOPPED,
            where=first.chat_title,
            where_href=first.href,
        )
    blocked = [output for output in card.outputs if output.never_ran]
    if blocked:
        # Auto-merge is on and waits on a required check that never started (#2275): nothing
        # is working, and nothing will until a person starts that check or merges by hand.
        first = blocked[0]
        names = ", ".join(first.never_ran)
        # Its summary names no pull request (#3720); ``where`` links the first.
        return status(
            ATTENTION,
            "Merge blocked",
            f"Waits for {names}, which never ran.",
            "GitHub merges it by itself once that check passes.",
            next="a required check",
            you="Start the missing check, or merge by hand",
            kind=MERGE_BLOCKED,
            where=first.label,
            where_href=first.url,
        )
    if verification is not None and verification.status in {"running", "queued"}:
        return status(ACTIVE, "Verifying", verification.label + ".")
    if card.jobs:
        # A chat queued a job and ended its turn (#2573): the job is what moves next.
        job = card.jobs[0]
        more = f" (+{len(card.jobs) - 1} more)" if len(card.jobs) > 1 else ""
        return status(
            ACTIVE,
            "Job running" if job.state == "running" else "Job queued",
            f"{_job_line(job)}{more}.",
            next="the job to finish",
            kind=WAITING_JOB,
        )
    # Below, nothing but the turn itself (``_TURN_ONLY``): a chat mid-turn says Working (#2590).
    return status(IDLE, "Idle", "Nothing is running.")


# --- the front page (#2219) ----------------------------------------------------------------------

# The front page's sections. A Work is in exactly one, picked from its status above, so the
# front page and the Work page can never disagree about whether a Work needs someone.
NEEDS_YOU = "needs_you"
IN_PROGRESS = "active"
FINISHED = "finished"
QUIET = "idle"  # recent, nothing current and not finished: counted, not listed

# How many finished Works the front page lists; the rest are on /works.
MAX_FINISHED = 5
# How many Works Recently stopped lists (#2283): a shortcut to where they landed, not a list.
MAX_STOPPED = 5
# How many rows Recently opened lists (#4962).
MAX_OPENED = 5


@dataclass(frozen=True)
class FrontRow:
    """One Work on the front page, in a line or two: never the Work page's detail."""

    card: WorkCard
    status: WorkStatus
    section: str
    reason: str  # what the row says under the title
    action: str = ""  # Needs you only: "Answer" or "Open"
    rank: int = 0  # Needs you only: the stronger dependency first
    # Needs you only: the operator's category and actions (``work_attention``, #2236), which
    # the row shows in place of the technical headline and reason above.
    attention: Any = None
    # Needs you only (#2283): when the Work entered its current category, and whether that was
    # after the operator last opened the Work's page (``work_stops``).
    stopped_at: datetime | None = None
    unseen: bool = False
    # A parent issue's row with its sub-issues' Works folded in (#3622, ``work_tree.fold``):
    # the children shown under it, its own row as built, the child whose state the row shows
    # when that is not its own, and the progress line ("3/7 done · 1 waits for you").
    children: tuple[FrontRow, ...] = ()
    own: FrontRow | None = None
    lead: FrontRow | None = None
    progress: str = ""
    # A wayfinder map's row (#3696, ``wayfinder_map.Progress``): its title, counts and the
    # questions its tickets wait on. None for every other row.
    map: Any = None
    # A map's children that wait on another of its tickets, not on the owner (#3736,
    # ``work_tree._held_tickets``): folded in, but never a Needs you of their own.
    held: frozenset[str] = frozenset()
    # Whole days since the Work last moved once it is past ``IDLE_AFTER`` (#4633,
    # ``idle_days``), which draws the row as one line; 0 for a row drawn whole.
    idle_days: int = 0

    @property
    def starred(self) -> bool:
        """The row's Work is starred, or one folded into it: such a row is never cut and leads
        its group. ``card.starred`` is the Work's own star, the one its page takes off."""
        return any(getattr(row.card, "starred", False) for row in (self, *self.children))

    @property
    def revision(self) -> str:
        stopped = self.stopped_at.isoformat() if self.stopped_at is not None else ""
        base = f"{self.card.revision}:{stopped}:{int(self.unseen)}"
        if self.idle_days:
            base = f"{base}:idle{self.idle_days}"
        if not self.children and not self.progress:
            return base
        # A parent row redraws when any child it shows, or its sub-issue count, changes (#3622),
        # and when another child leads it: its words and the chat it opens are that one's (#5793).
        kids = "|".join(child.revision for child in self.children)
        shown = f"{kids}|{self.progress}|{self.actor.work_id}|{self.opens.chat_href}"
        tree = hashlib.sha1(shown.encode(), usedforsecurity=False)
        return f"{base}:{tree.hexdigest()[:12]}"

    @property
    def actor(self) -> WorkCard:
        """The Work the row's controls act on: the leading child's, when the row shows one."""
        return self.lead.card if self.lead is not None else self.card

    @property
    def opens(self) -> WorkCard:
        """The Work whose chat a tap on the row opens (#5793): the sub-issue that needs the
        person and whose words the row shows, when it has a chat; else the row's own Work."""
        return self.actor if self.section == NEEDS_YOU and self.actor.chat_href else self.card

    @property
    def asked(self) -> Any:
        """The question a map's row says (#3696): its leading Work's, the one a tap opens, so
        the words and the chat are never two tickets' (#5793). None when that one asks none."""
        if self.map is None or self.section != NEEDS_YOU:
            return None
        return next((q for q in self.map.questions if q.work_id == self.actor.work_id), None)

    @property
    def buttons(self) -> tuple:
        """Needs you only: the controls for the operator's current actions (#2237)."""
        from .work_actions import buttons

        return buttons(self.actor, self.attention, self.status.where_href)

    @property
    def continued(self) -> datetime | None:
        """Finished only: when a chat carried on in the done Work (#2357), else None."""
        if self.section != FINISHED:
            return None
        return continued_at(self.card.finished_at, self.card.last_activity)

    @property
    def finished_order(self) -> datetime | None:
        """A finished row's place in time: the continued chat, else when it finished."""
        return self.continued or self.card.finished_at

    @property
    def finish(self) -> Any:
        """A row waiting for Finish (#2510): that one press, where the row shows its age."""
        from .work_actions import finish_button

        return finish_button(self.actor)

    @property
    def finish_all_id(self) -> str:
        """The Work **Finish all** takes this row for (#4623), or "": only an Issue closed row
        whose Finish asks nothing, since one press for all must not answer for an open pull
        request. The actor's, as the row's own Finish."""
        from .work_attention import ISSUE_CLOSED

        if getattr(self.attention, "category", "") != ISSUE_CLOSED:
            return ""
        actor = self.actor
        if not actor.awaiting_finish or actor.finish_held or self.finish.confirm:
            return ""
        return actor.work_id

    @property
    def source(self) -> str:
        """``repo#n``: the owner is the same on nearly every row and costs a phone its width."""
        repository, _, number = self.card.source_label.rpartition("#")
        return f"{repository.rsplit('/', 1)[-1]}#{number}" if number else self.card.source_label

    @property
    def number(self) -> str:
        """``#n``, for a page whose rows all share one repository."""
        _, mark, number = self.card.source_label.rpartition("#")
        return f"#{number}" if mark and number else self.source

    @property
    def line(self) -> str:
        """The row's one line (#2254): a Needs you reason in plain words, else ``reason``.

        A parent row showing a child's state names that child first (#3622)."""
        from .work_wording import plain_reason

        if self.lead is not None:
            lead = self.lead
            same = lead.card.source_label.rpartition("#")[0].casefold() == (
                self.card.source_label.rpartition("#")[0].casefold()
            )
            said = lead.line or lead.status.headline
            return f"{lead.number if same else lead.source}: {said}"
        if self.attention is not None:
            from .work_attention import NEEDS_REVIEW

            line = plain_reason(self.attention.reason)
            if not line and self.attention.category == NEEDS_REVIEW:
                return "Waiting for your review"
            return line
        return self.reason

    @property
    def glyph(self) -> str:
        """Needs you only: the category's glyph, so it never rests on colour alone."""
        from .work_attention import GLYPHS

        return GLYPHS.get(self.attention.category, "") if self.attention is not None else ""

    @property
    def live(self) -> bool:
        """Listed under Live checking: merged, before its live check is recorded (#3578)."""
        return self.section == IN_PROGRESS and self.status.kind in _LIVE

    @property
    def waits(self) -> bool:
        """Waits on something: an automatic wait such as a job (#2573), a Controller Work's idle
        agent (#5877) or unknown decision with no chat running (#5883), or a parked Work. The
        maps count it as not working; ``front_sections`` lists a parked one under Parked
        (#4305)."""
        return self.section == IN_PROGRESS and self.status.kind in _IDLE_KINDS

    @property
    def parked(self) -> bool:
        """Listed under Parked (#4305): a person asked it to wait for their message (#3560),
        so it waits on nothing automatic and is kept out of Waiting. Read from the row's
        status, not its card: a folded parent shows its leading child's status on its own card."""
        return self.section == IN_PROGRESS and self.status.kind == PARKED_WAIT

    @property
    def trying(self) -> bool:
        """Listed under Waiting for a try: only a person can see it works (#4210)."""
        return self.section == IN_PROGRESS and self.status.kind == AWAITING_TRY

    @property
    def testing(self) -> bool:
        """Listed under In testing (#5225): ready, and a person tests it before the Merge."""
        return self.section == IN_PROGRESS and self.status.kind == IN_TESTING

    @property
    def controlled(self) -> tuple:
        """Merge during review too (#6008), or the control for a Needs you row."""
        if getattr(self.actor, "controller", None) is None or (
            self.section != NEEDS_YOU and not self.actor.controller.early_merge
        ):
            return ()
        from .work_actions import controller_buttons

        return controller_buttons(self.actor)

    @property
    def tried(self) -> tuple:
        """A Controller Work's Doesn't work while it waits for a try (#4210, #5826)."""
        from .work_actions import tried_buttons

        return tried_buttons(self.actor)


@dataclass(frozen=True)
class FrontGroup:
    """One category of Needs you on the front page, in ``work_attention.FRONT_ORDER``."""

    category: str
    label: str
    glyph: str
    rows: tuple[FrontRow, ...]
    # What the group means, beside its header, when the label alone does not say (#2888).
    note: str = ""

    @property
    def new(self) -> int:
        """Rows that stopped here since the operator last opened them (#2283)."""
        return sum(1 for row in self.rows if row.unseen)


def _needs_you(card: WorkCard, story: WorkStatus) -> tuple[str, str, int]:
    """(reason, action, rank) of a Work waiting on a person, or ("", "", -1) if it is not.

    A question a chat asks is the strongest, then anything else that waits on a person, then
    a problem. A Work whose issue closed waits on a person too, until someone finishes it (#2510).
    """
    if story.kind == NOT_STARTED:
        return "No agent works on this issue", "Open", 3
    if card.controller is not None and story.kind not in {CHAT_QUESTION, CHAT_ACTION}:
        # The Controller's owner blockers are the only other wait on a person (#5826); a date
        # the owner set holds them until then, as on any Work (#5766).
        owner = card.controller.owner_blockers if card.controller.known else ()
        if not owner or story.kind == PARKED_WAIT:
            return "", "", -1
        return blocker_line(owner[0]), "Open", 1
    if story.tone == DONE and card.awaiting_finish:
        return "The issue closed; finish the Work when you are done with it", "Open", 3
    asking = [item for item in waiting_attention(card) if item.asks]
    if story.kind == CHAT_QUESTION and asking:
        # The headline already says it waits for an answer; say only what it adds.
        count = len(asking)
        state = asking[0].state
        what = state.replace("_", " ") if state != "waiting" else ""
        more = f"{count} questions" if count > 1 else ""
        # Only a question in the chat's text is answered by a message; a form is filled in on
        # the chat's own page (#2235).
        action = "Answer" if asking[0].answered_by_message else "Open"
        return " · ".join(part for part in (what, more) if part), action, 0
    if story.kind in {CHAT_ACTION, CHAT_STOPPED}:
        # A chat waits on a person, but not for an answer (#2224); the row never names it.
        reason = "Waiting on a chat's own page" if story.kind == CHAT_ACTION else "A chat stopped"
        return reason, "Open", 0
    if story.tone == ATTENTION:
        return story.summary.rstrip("."), "Open", 1
    if story.tone == PROBLEM:
        reason = story.summary.rstrip(".")
        return (f"{reason}: {story.detail}" if story.detail else reason), "Open", 2
    return "", "", -1


def waiting_story(card: WorkCard, story: WorkStatus | None = None) -> WorkStatus:
    """The story a Work's Needs you is judged on: ``work_status(card)``, except while only a
    background notification woke its chats (#2760).

    Then the headline still says Working (#2590), but nobody answered, so the wait under it
    stands: the front page keeps the Work in Needs you rather than dropping it for a few
    seconds, and the Work's own page offers the same actions its row does.
    """
    story = story if story is not None else work_status(card)
    if held_by_date(card):
        return story
    if card.controller is not None:
        return story  # one status: a woken chat's wait is in it already (#5826)
    if not card.woke_itself or story.tone == DONE:
        return story
    if _needs_you(card, story)[2] >= 0:
        return story
    waiting = _read_status(card)
    return waiting if _needs_you(card, waiting)[2] >= 0 else story


def front_row(card: WorkCard, *, current: bool) -> FrontRow:
    """Which front-page section a Work belongs in, and the one line it says there.

    ``current`` is the Work's Active classification (#2201): current evidence, never age.
    """
    story = work_status(card)
    controller = card.controller
    if story.tone == DONE and (
        not card.awaiting_finish or (controller is not None and controller.known)
    ):
        # The section and its mark already say it finished; only a merge adds anything, and
        # never which pull requests (#3720).
        merged = any(output.state == "merged" for output in card.outputs)
        reason = "Merged" if merged else ""
        return FrontRow(card, story, FINISHED, reason)
    waiting = waiting_story(card, story)
    reason, action, rank = _needs_you(card, waiting)
    if rank >= 0:
        from .work_attention import operator_attention

        attention = operator_attention(card, waiting)
        return FrontRow(card, story, NEEDS_YOU, reason, action, rank, attention)
    if story.kind == CONTROLLER_UNKNOWN and controller and controller.known:
        line = "Will retry on the next scan"
    elif story.kind in _WAITS:
        # What it waits on says more than its next step (#2573): the blockers, the job, the merge.
        line = story.summary.rstrip(".")
    else:
        line = f"Next: {story.next}" if story.next else story.summary.rstrip(".")
    # A Controller Work is in progress, whatever its age (#5826): the Controller says whether
    # it is done.
    current = current or card.date is not None or controller is not None
    return FrontRow(card, story, IN_PROGRESS if current else QUIET, line)


# A Work that has not moved for longer than this is one line on the front page (#4633).
IDLE_AFTER = timedelta(hours=48)


def _last_moved(row: FrontRow) -> datetime | None:
    """When a row's Work last moved, or None for one that is moving now or has no known time.

    A finished Work goes by when it finished, or by the chat that carried on in it. Any other
    goes by its chats, or by when it last came to need a person if that is newer. A parent row
    is as recent as its newest folded Work.
    """
    members = (row, *row.children)
    if any(member.card.working_count for member in members):
        return None
    times: list[datetime | None] = []
    for member in members:
        ended = member.finished_order if member.section == FINISHED else None
        times += [ended] if ended else [member.card.last_activity, member.stopped_at]
    return max((when for when in times if when is not None), default=None)


def idle_days(row: FrontRow, now: datetime) -> int:
    """Whole days since a row's Work last moved, once past ``IDLE_AFTER``; else 0."""
    moved = _last_moved(row)
    if moved is None or now - moved <= IDLE_AFTER:
        return 0
    return (now - moved).days


def idle_deadline(rows: Sequence[FrontRow], now: datetime) -> datetime | None:
    """When the first of these rows goes idle, or has its age in days grow, by itself."""
    due = []
    for item in (item for row in rows for item in (row, *row.children)):
        moved = _last_moved(item)
        if moved is None:
            continue
        # A second late, as a row goes idle only once strictly past ``IDLE_AFTER``.
        ripe = moved + IDLE_AFTER + timedelta(seconds=1)
        while_idle = moved + timedelta(days=(now - moved).days + 1)
        due.append(while_idle if now >= ripe else ripe)
    return min(due, default=None)


# The counts-line keys whose words change with the count: (one, several).
SUMMARY_PLURALS = {"answer": ("question", "questions"), "review": ("review", "reviews")}


def summary_words(key: str, count: int) -> str:
    one, many = SUMMARY_PLURALS[key]
    return one if count == 1 else many


@dataclass(frozen=True)
class FrontSections:
    needs_you: tuple[FrontRow, ...] = ()
    active: tuple[FrontRow, ...] = ()
    finished: tuple[FrontRow, ...] = ()
    active_more: int = 0  # Active Works past the section's display limit
    finished_more: int = 0  # finished Works past ``MAX_FINISHED``
    quiet: int = 0  # recent Works with nothing current and nothing finished
    # Every listed Work is in one repository, so a row can say ``#n`` alone.
    one_repository: bool = True
    # Current Works waiting only on something automatic, kept out of ``active``: a job or the
    # deck's own wait (#2573).
    waiting: tuple[FrontRow, ...] = ()
    # The Needs you rows that most recently stopped, newest first (#2283): each is also in
    # its category, so this is a shortcut to where it landed, never a move.
    stopped: tuple[FrontRow, ...] = ()
    # Current Works merged and checked live now (#3578), kept out of ``active`` and ``waiting``.
    live: tuple[FrontRow, ...] = ()
    # Starred Works with nothing current and nothing finished (#4121): quiet, but still listed.
    idle: tuple[FrontRow, ...] = ()
    # Current Works a person parked until they write (#4305), kept out of ``waiting``.
    parked: tuple[FrontRow, ...] = ()
    # Current Works only a person can check live (#4210), kept out of Needs you and Working.
    trying: tuple[FrontRow, ...] = ()
    # Current Works In testing (#5225): ready, with a person testing them; out of Needs you.
    testing: tuple[FrontRow, ...] = ()
    # The ``finished`` rows listed only for their star (#4121): finished too long ago, or with
    # no known finish time, for Recently finished. Starred lists them and no other group.
    kept: frozenset[str] = frozenset()

    @property
    def rows(self) -> tuple[FrontRow, ...]:
        """Every row the sections hold, each once; Recently stopped only repeats Needs you."""
        return (
            *self.needs_you, *self.active, *self.waiting, *self.live, *self.trying,
            *self.testing, *self.idle, *self.finished, *self.parked,
        )

    @property
    def starred(self) -> tuple[FrontRow, ...]:
        """The page's Starred group (#4121): every listed starred Work, most needing you first.
        A starred Work folded under a parent is its own row here, never its parent's (#6055):
        what is listed is what its own page can unstar.

        Only a display: each row stays in its own section and its own group lists it too
        (#4745), so the counts line, the top bar's list and everything else that asks what a
        Work is doing read it the same. A folded row has no stop time here: its parent's row
        already chimes for that stop (``work_stop_sound.js``)."""
        return tuple(
            item if item is row else replace(item, stopped_at=None)
            for section in (
                self.needs_you, self.active, self.waiting, self.live, self.trying, self.testing,
                self.idle, self.finished, self.parked,
            )
            for row in section
            for item in (row, *row.children)
            if item.card.starred
        )

    def opened(self, visited: Sequence[str], limit: int = MAX_OPENED) -> tuple[FrontRow, ...]:
        """The page's Recently opened group (#4962): the rows of the Works a person last
        opened, in ``visited``'s order (newest first), at most ``limit``.

        Only a display, like Starred: each row stays in its own group too. A Work folded
        under a parent's row shows as its own row; one the page does not list (quiet, or
        finished over a week ago) is left out rather than built here."""
        by: dict[str, FrontRow] = {}
        for row in (
            *self.needs_you, *self.active, *self.waiting, *self.live, *self.trying, *self.testing,
            *self.idle, *self.recent, *self.parked,
        ):
            for item in (row, *row.children):
                by.setdefault(item.card.work_id.casefold(), item)
        found: list[FrontRow] = []
        seen: set[str] = set()
        for work_id in visited:
            key = work_id.casefold()
            row = by.get(key)
            if row is None or key in seen:
                continue
            seen.add(key)
            found.append(row)
            if len(found) >= limit:
                break
        return tuple(found)

    @property
    def starred_new(self) -> int:
        return sum(1 for row in self.starred if row.unseen)

    @property
    def recent(self) -> tuple[FrontRow, ...]:
        """The rows Recently finished lists: ``finished`` without those only a star keeps."""
        return tuple(row for row in self.finished if row.card.work_id not in self.kept)

    @property
    def new(self) -> int:
        """Needs you rows that stopped since the operator last opened them (#2283)."""
        return sum(1 for row in self.needs_you if row.unseen)

    @property
    def stopped_new(self) -> int:
        return sum(1 for row in self.stopped if row.unseen)

    @property
    def needs_you_works(self) -> tuple[FrontRow, ...]:
        """Every Work in Needs you on its own row, a parent's folded children unfolded (#3622).

        What tells a person per Work (the top bar's list, a needs-you wake-on) reads this, so a
        child's question is still its own Work's there, under its own id."""
        found: list[FrontRow] = []
        for row in self.needs_you:
            if row.own is None:
                found.append(row)
                continue
            found.extend(
                item
                for item in (row.own, *row.children)
                if item.section == NEEDS_YOU and item.card.work_id not in row.held
            )
        return tuple(found)

    @property
    def groups(self) -> tuple[FrontGroup, ...]:
        """Needs you by category, in the front page's order; each keeps Needs you's order."""
        return self._grouped(self.needs_you)

    def _grouped(self, rows: Sequence[FrontRow]) -> tuple[FrontGroup, ...]:
        from .work_attention import FRONT_ORDER, GLYPHS, LABELS, NOTES

        by: dict[str, list[FrontRow]] = {}
        for row in rows:
            category = row.attention.category if row.attention is not None else ""
            by.setdefault(category, []).append(row)
        known = [category for category in FRONT_ORDER if category in by]
        # A category the order does not know yet is listed last rather than dropped.
        known += [category for category in by if category not in FRONT_ORDER]
        return tuple(
            FrontGroup(category, LABELS.get(category, "Needs you"), GLYPHS.get(category, "!"),
                       tuple(by[category]), NOTES.get(category, ""))
            for category in known
        )

    def groups_in(self, place: str) -> tuple[FrontGroup, ...]:
        """The groups listed at one place in the front page's flow (``FRONT_PLACES``). A
        starred row is in its group as well as in Starred (#4745)."""
        from .work_attention import FRONT_PLACES

        return tuple(
            group for group in self._grouped(self.needs_you)
            if FRONT_PLACES.get(group.category, "cleanup") == place
        )

    def groups_of(self, part: str) -> tuple[FrontGroup, ...]:
        """The groups one live part lists (#5131): its own category's, and in the last part
        any category ``FRONT_ORDER`` does not know yet."""
        from .work_attention import FRONT_ORDER

        return tuple(
            group for group in self._grouped(self.needs_you)
            if group.category == part
            or (part == FRONT_ORDER[-1] and group.category not in FRONT_ORDER)
        )

    @property
    def finishable(self) -> tuple[FrontRow, ...]:
        """The rows the page's Finish all may take (#4623): the Issue closed group's own, but
        never a starred one, though the group lists it now (#4745)."""
        return tuple(row for row in self.needs_you if row.finish_all_id and not row.starred)

    @property
    def summary(self) -> tuple[tuple[str, int, str], ...]:
        """``(key, count, words)`` for the counts line at the top, zero counts left out."""
        from .work_attention import SUMMARY_GROUPS

        counts = {group.category: len(group.rows) for group in self.groups}
        # The groups each count adds up are the ones its link jumps to (#5324).
        of = {key: sum(counts.get(c, 0) for c in groups) for key, groups in SUMMARY_GROUPS.items()}
        items = (
            ("new", self.new, "new"),
            ("running", len(self.active), "running"),
            ("merge", of["merge"], "to merge"),
            ("stuck", of["stuck"], "stuck"),
            ("cleanup", of["cleanup"], "cleanup"),
            ("answer", of["answer"], summary_words("answer", of["answer"])),
            ("review", of["review"], summary_words("review", of["review"])),
        )
        return tuple(item for item in items if item[1])

    @property
    def summary_plurals(self) -> dict[str, tuple[str, str]]:
        return SUMMARY_PLURALS

    @property
    def summary_by_project(self) -> dict[str, dict[str, int]]:
        """Each counts-line key's count per project (#2311), zero counts left out, so the
        page can take a project it hides out of the counts line too."""
        projects = {row.card.project for row in (*self.needs_you, *self.active)}
        by: dict[str, dict[str, int]] = {}
        for project in sorted(projects):
            part = replace(
                self,
                needs_you=tuple(row for row in self.needs_you if row.card.project == project),
                active=tuple(row for row in self.active if row.card.project == project),
            )
            for key, count, _ in part.summary:
                by.setdefault(key, {})[project] = count
        return by


def front_sections(
    rows: Sequence[FrontRow],
    *,
    now: datetime | None = None,
    max_active: int = 20,
) -> FrontSections:
    """The rows sorted into sections, each Work once, and only then bounded.

    Needs you: the most recent Work activity first, never cut; the page groups it by
    category, and each category keeps that order (#2267). Active: the most recent Work
    activity, the first ``max_active`` listed and the rest counted. Live checking (#3578): the
    in-progress Works merged and checked live, never cut.
    Finished: the newest ``MAX_FINISHED`` by when the Work finished (its issue's
    ``closed_at``), within ``RECENT_WORK`` of ``now``; one that finished before that is not
    called recent and is only counted as quiet. A done Work whose chat carried on well after
    it finished goes by that chat's activity instead, for both (#2357). A done Work whose
    finish time is not known yet is counted among the finished ones past the list, never as
    quiet (#2226).
    The Work id breaks every tie, so a refresh with nothing new renders the same order.
    A starred Work is never cut (#4121): the page lists it in Starred
    (``FrontSections.starred``) as well as in its own group (#4745), and it takes no place
    from the bounds on Active and Finished. A finished one stays however long ago it
    finished, or with no known finish time, and an open one that went quiet is listed in
    ``idle`` rather than counted; Starred alone lists those (``kept``, ``idle``), since no
    other group would.
    Recently stopped is the ``MAX_STOPPED`` shown Needs you rows with the newest
    ``stopped_at`` (#2283); a row with none yet, or whose issue closed (#3388), is not
    listed there. A star changes nothing in it (#4745): a starred stop takes a place like any
    other, and is past the bound like any other, since Starred lists it anyway.
    """

    def stamp(row: FrontRow) -> float:
        when = row.card.last_activity
        return when.timestamp() if when is not None else 0.0

    by: dict[str, list[FrontRow]] = {
        NEEDS_YOU: [], IN_PROGRESS: [], FINISHED: [], QUIET: []
    }
    if now is not None:
        # A folded Work too: Starred and Recently opened list it as its own row (#6055).
        rows = [
            replace(
                row,
                idle_days=idle_days(row, now),
                children=tuple(
                    replace(child, idle_days=idle_days(child, now)) for child in row.children
                ),
            )
            for row in rows
        ]
    unknown = 0  # finished, but when is not known yet: counted as finished, never as quiet
    kept: set[str] = set()  # finished rows only their star lists
    for row in rows:
        section = row.section
        ended = row.finished_order
        if section == FINISHED:
            old = ended is not None and now is not None and now - ended > RECENT_WORK
            if row.starred:
                if ended is None or old:
                    kept.add(row.card.work_id)
            elif ended is None:
                unknown += 1
                continue
            elif old:
                section = QUIET
        by[section].append(row)
    def order(row: FrontRow) -> tuple[bool, float, str]:
        # A starred Work first in its section (#3116), then the most recent activity.
        return not row.starred, -stamp(row), row.card.work_id

    needs = sorted(by[NEEDS_YOU], key=order)
    active = sorted(by[IN_PROGRESS], key=order)
    live = [row for row in active if row.live]
    active = [row for row in active if not row.live]
    trying = [row for row in active if row.trying]
    active = [row for row in active if not row.trying]
    testing = [row for row in active if row.testing]
    active = [row for row in active if not row.testing]
    parked = [row for row in active if row.parked]
    active = [row for row in active if not row.parked]
    waiting = [row for row in active if row.waits]
    active = [row for row in active if not row.waits]
    # A star is never cut from Active or Finished: their bounds count only the unstarred rows.
    active_limit = max_active + sum(1 for row in active if row.starred)
    def finished_rank(row: FrontRow) -> tuple[bool, float, str]:
        # Only a starred row can have no finish time here: it goes after those that have one.
        ended = row.finished_order
        return not row.starred, -ended.timestamp() if ended else 0.0, row.card.work_id

    finished = sorted(by[FINISHED], key=finished_rank)
    finished_limit = MAX_FINISHED + sum(1 for row in finished if row.starred)
    idle = sorted((row for row in by[QUIET] if row.starred), key=order)
    from .work_attention import ISSUE_CLOSED, UNSTARTED

    # A closed issue only waits for Finish: it is not a stop worth a shortcut (#3388). Nor is
    # an issue no agent ever started on (#3558).
    stopped = sorted(
        (
            row for row in needs
            if row.stopped_at is not None
            and getattr(row.attention, "category", "") not in {ISSUE_CLOSED, UNSTARTED}
        ),
        key=lambda row: (-row.stopped_at.timestamp(), row.card.work_id),
    )[:MAX_STOPPED]
    shown = (
        *needs, *active[:active_limit], *waiting, *live, *trying, *testing,
        *idle, *finished[:finished_limit], *parked,
    )
    repositories = {row.card.source_label.rpartition("#")[0].casefold() for row in shown}
    return FrontSections(
        needs_you=tuple(needs),
        active=tuple(active[:active_limit]),
        finished=tuple(finished[:finished_limit]),
        active_more=max(0, len(active) - active_limit),
        finished_more=max(0, len(finished) - finished_limit) + unknown,
        quiet=len(by[QUIET]) - len(idle),
        one_repository=len(repositories) <= 1,
        waiting=tuple(waiting),
        live=tuple(live),
        trying=tuple(trying),
        testing=tuple(testing),
        idle=tuple(idle),
        stopped=tuple(stopped),
        parked=tuple(parked),
        kept=frozenset(kept),
    )


# --- where a message to the Work goes -------------------------------------------------------


@dataclass(frozen=True)
class MessageTarget:
    """The chat a Work-level message is delivered to, chosen by the deck, not the operator.

    ``answer`` is true only when a message to that chat is the answer to its question
    (``WorkAttention.answered_by_message``), so the page offers **Answer question** rather
    than a plain message. An interaction form or approval on the chat's own page never sets
    it (#2224).
    """

    session_key: str
    title: str
    href: str
    answer: bool = False
    why: str = ""
    # The question a message to it answers (``WorkAttention.question_key``, #5341); "" when
    # it answers none or the question has no known identity.
    question_key: str = ""
    # Chosen only as the working or latest chat: the Work Controller's own chat opens before
    # it (``opening_chat``, #5886).
    fallback: bool = False


def message_target(
    card: WorkCard,
    chats: Sequence[WorkChat],
    can_send: Callable[[str], bool],
) -> MessageTarget | None:
    """Which chat takes a message sent to this Work, or None when none can.

    In order: a chat whose question is the Work's attention; a chat waiting on its own page;
    a chat that stopped and is the Work's attention; a working chat; the most recently
    active chat. Only a chat that can take a message now (``can_send``) is chosen.
    """

    def chat_of(session_key: str) -> WorkChat | None:
        return next(
            (
                chat
                for chat in chats
                if chat.session_key == session_key
                or session_key in chat.legs
            ),
            None,
        )

    def target(chat: WorkChat | None, key: str, title: str, href: str, **fields: Any):
        if chat is not None:
            key, title, href = chat.session_key, chat.title, chat.href
        return MessageTarget(key, title, href, **fields) if can_send(key) else None

    def why(item: WorkAttention) -> str:
        if item.answered_by_message:
            return "its question is what this Work waits on"
        if item.interaction:
            return "it waits on you on its own page, and a message does not settle that"
        return "it stopped and is waiting for a look"

    answering = [item for item in card.attention if item.answered_by_message]
    waiting = [item for item in card.attention if item.interaction]
    # The status's own test (#2327): a chat that handed off, or one that restarts by itself,
    # has not stopped for a look.
    stopped = [
        item
        for item in waiting_attention(card)
        if not (item.asks or item.interaction or item.recovering)
    ]
    for item in (*answering, *waiting, *stopped):
        found = target(
            chat_of(item.session_key),
            item.session_key,
            item.chat_title,
            item.href,
            answer=item.answered_by_message,
            why=why(item),
            question_key=item.question_key if item.answered_by_message else "",
        )
        if found is not None:
            return found
    ordered = sorted(
        chats,
        key=lambda chat: (
            chat.working,
            chat.last_activity.timestamp() if chat.last_activity else 0.0,
        ),
        reverse=True,
    )
    for chat in ordered:
        why = "it is working on this Work" if chat.working else "it is this Work's latest chat"
        found = target(chat, chat.session_key, chat.title, chat.href, why=why, fallback=True)
        if found is not None:
            return found
    return None


def opening_chat(
    target: MessageTarget | None,
    chats: Sequence[WorkChat],
    main: tuple[str, str] | None = None,
) -> tuple[str, str] | None:
    """``(session key, path)`` of the chat a Work opens into: the one a message would go to
    for a question, a wait or a stop, else ``main``, the chat the Work Controller started it
    in (#5886), else the one a message would go to as the working or latest chat, else the
    first of the Work's chats, else None. A desktop opens it beside the Work (#2345) and a
    phone's front-page row opens it instead of the Work (#2512), so both layouts read this
    one choice."""
    if target is not None and not (main is not None and target.fallback):
        return target.session_key, target.href
    if main is not None:
        return main
    if chats:
        return chats[0].session_key, chats[0].href
    return None
