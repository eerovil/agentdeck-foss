"""The Work page's story: one status, and where a message goes (#2218).

The Work page leads with a few lines an operator reads at a glance — what is happening, what
happens next, whether they have to do anything — and a way to send the Work an instruction
without first picking a chat. Everything here is a *reading* of facts the Work card already
carries (`work_overview.WorkCard`). Nothing is stored and nothing schedules on it: it is
presentation, not a second lifecycle.

The Work Controller's decision is the status (#6164). A chat's open question comes before it,
a closed Work it never ran reads Done, and an open Work it does not run has no status.

The tones are deliberately few. Healthy automation — a turn working, a job running — is
``active`` and calm. ``attention`` is reserved for a genuine human dependency (a chat asking
a question); ``problem`` is something that failed or cannot be confirmed; ``done`` is
settled.

Attention keeps its kind (#2224). Only a chat that really asks — a question-style pending
interaction or an unanswered open question — reads as **Needs your answer**, and only a
question in the chat's text, which a message answers, turns the message box into **Answer
question**; an interaction form, an approval or a browser step is settled on the chat's page.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from . import wayfinder_map, work_date, work_waits
from .models import question_parts
from .triage import CAUSE_UNREAD
from .work_facts import INTO_EPIC
from .work_hidden import asked_now
from .work_overview import (
    HANDOFF_STATES,
    WorkAttention,
    WorkCard,
    WorkChat,
    continued_at,
)

ACTIVE = "active"
ATTENTION = "attention"
PROBLEM = "problem"
DONE = "done"
IDLE = "idle"

# What kind of human attention the status is about (``WorkStatus.kind``), so the page never
# has to guess a question from "needs a person".
CHAT_QUESTION = "chat_question"
# A chat blocked on an approval or a browser step: settled on its own page, not answered.
CHAT_ACTION = "chat_action"
#: The same kind of wait, for a message its agent never read (#6694).
UNREAD_NEXT = "your look at the message"
#: A Work a person parked until they write (#4305): it waits, but on them, so the front page
#: lists it under Parked, not Waiting. Its row's status says so, which a folded parent keeps.
PARKED_WAIT = "parked_wait"
_WAITS = frozenset({PARKED_WAIT})
#: A Controller Work whose next step is its agent's while no chat on it runs a turn (#5877)
#: and it waits for something (``WorkCard.waits``): listed under Waiting.
AGENT_IDLE = "agent_idle"
#: The same, and it waits for nothing (#6106), nor did the deck's one ask help
#: (#6346, ``work_view._settled``): it could not go on, so it needs the person.
YOUR_TURN = "your_turn"
AGENT_STOPPED = "Agent stopped"
NOT_TOLD_HEAD = "Not known if its chat is working"
STOPPED_LINE = "The agent could not go on and needs your help"
#: Its agent listed steps or questions for the person (``person-steps``, #6346).
PERSON_STEPS = "person_steps"
# A draft of its agent waits (#6479). Never for whom: other people see this list.
DRAFT_STEP = "Look at the message its agent wrote for someone, in the conversations on this page"
YOUR_TURN_YOU = "Write in the chat, close the issue, or label it parked"
#: A Controller Work with no decision to show and no chat running a turn (#5883): waiting,
#: never Working.
CONTROLLER_UNKNOWN = "controller_unknown"
_IDLE_KINDS = _WAITS | {AGENT_IDLE, CONTROLLER_UNKNOWN}
# An open issue no agent works on (#3558): a person starts one or handles it themselves.
NOT_STARTED = "not_started"
# A wait on the person that is no question (#6701, ``work_waits``): a message the agent never
# acknowledged, say.
PERSON_WAIT = "person_wait"
# How much of a question the status repeats; the chat has the rest.
_QUESTION_SHOWN = 140

NOTHING_NEEDED = "Nothing needed"


@dataclass(frozen=True)
class WorkStatus:
    """The top of the Work page: one headline and the lines under it."""

    tone: str  # active | attention | problem | done | idle
    headline: str  # a few words, shown in capitals
    summary: str
    detail: str
    next: str  # what the deck waits for, or ""
    you: str  # what the operator has to do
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


def any_merged(card: WorkCard) -> bool:
    return any(output.state == "merged" for output in card.outputs)


def all_landed(card: WorkCard) -> bool:
    """Something merged and nothing is still open: the merge step has finished (#2316)."""
    return any_merged(card) and all(output.settled for output in card.outputs)


def is_over(card: WorkCard, story: WorkStatus) -> bool:
    """The Work finished. One whose issue closed waits for a person's Finish, unless the
    Controller ran it."""
    view = card.controller
    ran = view is not None and view.known
    return story.tone == DONE and (ran or not card.awaiting_finish)


def shown_stage(card: WorkCard, story: WorkStatus) -> str:
    """How far the Work's change has got, beside its status (#7063); "" where that says it
    already: a finished Work, and an issue no agent works on."""
    return "" if is_over(card, story) or card.start_label else card.stage


def _short(text: str) -> str:
    # The first paragraph, as the question box shows it in bold: the rest is context (#5755).
    text = " ".join(question_parts(text)[0].split())
    return text if len(text) <= _QUESTION_SHOWN else text[: _QUESTION_SHOWN - 1].rstrip() + "…"


def work_status(card: WorkCard) -> WorkStatus:
    """What the Work is doing, in the order an operator asks: now, next, and me?

    The page's status box, its category, its buttons and the front page all read this one:
    the Work Controller's decision (``controller_story``, #5826), after a chat's question.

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
        kind=PARKED_WAIT,
        where=story.where,
        where_href=story.where_href,
        asks_held=True,
    )
    if not _busy(card) or card.woke_itself:
        return waiting
    # A chat whose question is still open is not busy: this is another one, at work (#2590).
    detail = f"When it finishes: {waiting.summary}."
    return replace(_working(card, detail), asks_held=True)


def held_by_date(card: WorkCard) -> bool:
    """Whether the Work's date keeps it from the person now: a new question does not wait."""
    return card.date is not None and not card.date.new_question(asked_now(card))


def _moves_by_itself(card: WorkCard, story: WorkStatus) -> bool:
    if story.tone != ACTIVE:
        return False
    # A turn only its own notification opened leaves the wait under it (#2760).
    return not card.woke_itself or _job_moves(card)


def _status_today(card: WorkCard) -> WorkStatus:
    """``work_status`` without the Work's date."""
    if card.start_label:
        return _not_started(card)
    if card.controller is not None:
        return controller_story(card)
    if card.work_state == "done":
        return _closed(card)
    return _chat_wait(card) or _no_status(card)


# The Controller's statuses (``work_controller.policy.decide``) that end a Work.
CONTROLLER_DONE = frozenset({"completed"})
# A Controller Work waiting for the owner (#5826): any blocker of its names the owner.
CONTROLLER_OWNER = "controller_owner"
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


def _other_wait(card: WorkCard, blockers: Sequence[Any]) -> str:
    """What a Work with steps for the person also waits for, in one line; "" for nothing."""
    named = named_wait(card)
    deck = next((b for b in blockers if b.party == "deck"), None)
    if deck is not None and not (named and named.kind in {work_waits.REMINDER, work_waits.EVENT}):
        return f"{blocker_line(deck).rstrip('.')}."
    return named.full_line if named is not None else ""


def named_wait(card: WorkCard) -> work_waits.Wait | None:
    """The wait its line tells of: not one that is its agent's own next turn."""
    first = card.waits[0] if card.waits else None
    return None if first is None or first.who == work_waits.AGENT else first


def controller_story(card: WorkCard) -> WorkStatus:
    """A Work the Work Controller runs (#5826): its last decision is the status.

    Nothing here guesses: an unknown decision reads as unknown, never stopped or finished.
    A chat's open question or pending request keeps its own answer path, as on any Work.
    """
    view = card.controller
    status = (view.status or "unknown") if view.known else "status unknown"
    # Answering a chat does not wait on the Controller, so its question stays while the
    # Controller's own decision is unknown, and after it completed the Work: an agent often
    # asks in the reply right after the live check that completed it (#6078).
    asked = _chat_wait(card)
    if asked is not None:
        return replace(asked, detail=f"Work Controller: {status}.")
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
            kind="" if busy else CONTROLLER_UNKNOWN,
        )
    named = named_wait(card)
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
    summary = blocker_line(lead) if lead is not None else status.capitalize()
    if not summary.endswith((".", "!", "?")):
        summary += "."
    waiting = others[0] if others and view.status not in CONTROLLER_DONE else None
    headline = status.capitalize()
    more = detail = ""
    if view.press_held and not owner:
        # The owner asked for more after the Ready (#6126): Merge is back once the agent stops.
        headline = "Working"
        summary = "The agent is working. Merge is offered again when it stops."
    if view.action_held and not owner:
        # The owner answered, or the agent went on by itself (#6257).
        headline = "Working"
        summary = "The agent is working. Its request to you returns if it is still open then."
        if named is not None and not _busy(card):
            # The Mac command they approved runs (#6513); its outcome wakes the agent.
            tone, kind, headline, summary = IDLE, AGENT_IDLE, "Waiting", named.line
            detail = named.end
    if not owner and waiting and view.has("pull request unreadable", "deck"):
        # A failed read is a deck wait even when another pull has work in progress.
        tone, kind, headline = IDLE, CONTROLLER_UNKNOWN, "Deck can’t read a pull request"
        waiting = None
    if not owner and waiting is not None and waiting.party != "deck" and not _busy(card):
        # The agent's move, and no chat on the Work runs a turn (#5877): it waits for what its
        # waits say, or it stopped. An actor nobody knows is a wait too, never a stop (#6701).
        tone, kind, headline = IDLE, AGENT_IDLE, "Waiting for the agent"
        live_report = waiting.cause in {"waiting to check live", "live check failed"}
        if named is None and waiting.party != "agent":
            named = work_waits.unknown()
        if named is not None:
            # The front page's row shows this and the chat's last words, not the summary.
            untold = named.kind == work_waits.NOT_TOLD
            headline, detail = NOT_TOLD_HEAD if untold else "Waiting", named.end
            # [Help] A reminder may say less than the actual live-check report.
            if live_report and waiting.next_step not in named.line:
                if named.kind in {work_waits.REMINDER, work_waits.EVENT}:
                    more = named.full_line
                elif summary != named.line:
                    summary, more = named.line, summary
            else:
                summary, more = first_sentence(named.line)
            waiting = None
        elif not card.waits:
            tone, kind, headline, you = ATTENTION, YOUR_TURN, AGENT_STOPPED, YOUR_TURN_YOU
            waiting = None
            report = f"{summary} No check is scheduled." if live_report else ""
            summary = f"{STOPPED_LINE}."
            more = " ".join(part for part in (report, card.said, card.said_more) if part)
    elif not owner and waiting is not None and waiting.party == "agent" and status == "blocked":
        headline = "Working"  # the agent is on it: nothing blocks the Work (#6070)
    if (
        card.person_items
        and not owner
        and not (_busy(card) or card.parked_label or view.press_held or view.action_held)
    ):
        # What its agent listed for the person comes before anything else it waits for (#6346),
        # and stays once the Work completed (#6393).
        first, *rest = card.person_items
        tone, kind, headline, waiting = ATTENTION, PERSON_STEPS, "Needs answer", None
        summary = f"{first.rstrip('.')} (+{len(rest)} more)" if rest else first
        you, more = "Do it, then write in the chat", " · ".join(rest)
        if card.work_state == "done":
            you = "Answer in the chat, or press Finish to drop it"
        if first == DRAFT_STEP:
            you = "Send it or turn it down there"
            if card.work_state == "done":
                you += ", or press Finish to leave it"
        detail = _other_wait(card, others)
    return WorkStatus(
        tone=tone,
        headline=headline,
        summary=summary,
        detail=detail,
        next=f"{waiting.party}: {waiting.next_step}" if waiting and waiting.next_step else "",
        you=you,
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
    return not (card.working_count or card.unclear) and not any(
        item.interaction for item in waiting_attention(card)
    )


def _working(card: WorkCard, detail: str) -> WorkStatus:
    """A turn is running on the Work: Working, and ``detail`` says what follows it."""
    summary, where, where_href = _working_chats(card)
    return WorkStatus(
        tone=ACTIVE,
        headline="Working",
        summary=summary,
        detail=detail,
        # No next step, so the front page's row names who is working.
        next="",
        you=NOTHING_NEEDED,
        where=where,
        where_href=where_href,
    )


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


def _job_moves(card: WorkCard) -> bool:
    """A queued or running job moves the Work with no chat at work (#2573)."""
    verification = card.verification
    return bool(card.jobs) or (
        verification is not None and verification.status in {"running", "queued"}
    )


def _closed(card: WorkCard) -> WorkStatus:
    """A closed Work the Controller has no say on: over, or waiting for a person's Finish."""
    pulls = ", ".join(output.label for output in card.outputs if output.state == "merged")
    done = WorkStatus(
        tone=DONE,
        headline="Done",
        summary="This Work is finished.",
        detail=f"Merged {pulls}." if pulls else "",
        next="",
        you=NOTHING_NEEDED,
    )
    if not card.awaiting_finish:
        return done
    # The issue closed; the Work is over only when a person says so (#2510).
    return replace(
        done,
        headline="Issue closed",
        summary="The issue closed. Finish the Work when you are done with it.",
        you="Finish it",
    )


def _no_status(card: WorkCard) -> WorkStatus:
    """An open Work the Work Controller does not run (#6164): only a turn on it is known."""
    if _busy(card):
        return _working(card, "")
    if card.unclear:
        return WorkStatus(
            tone=IDLE,
            headline=NOT_TOLD_HEAD,
            summary=work_waits.not_told().line,
            detail="",
            next="",
            you=NOTHING_NEEDED,
            kind=AGENT_IDLE,  # never counted as working (#5883)
        )
    return WorkStatus(
        tone=IDLE,
        headline="No status",
        summary="The Work Controller is off for this Work.",
        detail="",
        next="",
        you=NOTHING_NEEDED,
    )


def _chat_wait(card: WorkCard) -> WorkStatus | None:
    """What a chat on the Work asks a person, or None: a question first, then an approval.

    A question never stands for an approval (#2225): each keeps its own action, and an
    approval beside a question still shows in the detail line.
    """
    waiting = waiting_attention(card)
    asking = [item for item in waiting if item.asks]
    acting = [item for item in waiting if item.interaction and not item.asks]

    def also(items: Sequence[WorkAttention]) -> str:
        names = ", ".join(item.chat_title for item in items)
        return f"Also waiting on its own page: {names}." if names else ""

    if asking:
        # A question asked through an interaction form is answered on the chat's page; only a
        # question in the chat's text by a message.
        first = asking[0]
        more = len(asking) - 1
        who = first.chat_title + (
            f" (and {more} more {'question' if more == 1 else 'questions'})" if more else ""
        )
        return WorkStatus(
            tone=ATTENTION,
            headline="Needs your answer",
            summary=(
                f"{who} asked: {_short(first.question)}"
                if first.question
                else f"{who} is waiting for your answer."
            ),
            detail=also(acting),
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
        unread = first.interaction == CAUSE_UNREAD
        what = _short(first.question) if first.question else "a pending request"
        return WorkStatus(
            tone=ATTENTION,
            headline="Chat is waiting on you",
            summary=(
                f"{first.chat_title} has not read your message"
                if unread
                else f"{first.chat_title} is waiting on: {what}"
            ),
            detail=also(acting[1:]),
            next=UNREAD_NEXT if unread else "your approval",
            you=(
                "Look at the message on the chat's page: send it again or put it away"
                if unread
                else "Continue in the browser from the chat's page"
                if first.interaction == "mcp_url"
                else "Approve or decline on the chat's page"
            ),
            kind=CHAT_ACTION,
            where=first.chat_title,
            where_href=first.href,
        )
    yours = next((wait for wait in card.waits if wait.who == work_waits.PERSON), None)
    if yours is not None:
        return WorkStatus(
            tone=ATTENTION,
            headline="Needs you",
            summary=yours.line if yours.what else "Something in its chat waits for you.",
            detail="",
            next="",
            you="Open the chat",
            kind=PERSON_WAIT,
        )
    return None


# --- the front page (#2219) ----------------------------------------------------------------------

# The front page's sections. A Work is in exactly one, picked from its status above, so the
# front page and the Work page can never disagree about whether a Work needs someone.
NEEDS_YOU = "needs_you"
IN_PROGRESS = "active"
FINISHED = "finished"
QUIET = "idle"  # recent, nothing current and not finished: counted, not listed

# How long a finished Work stays on the front page, however many there are; after that it is
# under Show older (#6268, the owner's pick).
FINISHED_SHOWN = timedelta(hours=24)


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
    # when that is not its own, and the progress line ("3/7 issues closed · 1 waits for you").
    children: tuple[FrontRow, ...] = ()
    own: FrontRow | None = None
    lead: FrontRow | None = None
    progress: str = ""
    # GitHub's (done, total) of the sub-issues, when known: the front page's bar (#6122).
    counts: tuple[int, int] | None = None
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
    def stage(self) -> str:
        """``shown_stage``; an epic's row tells of its parts instead."""
        epic = self.children or self.counts
        return "" if epic or self.section == FINISHED else shown_stage(self.card, self.status)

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
        # and when another child leads it: its words are that one's (#5793).
        kids = "|".join(child.revision for child in self.children)
        shown = f"{kids}|{self.progress}|{self.actor.work_id}"
        tree = hashlib.sha1(shown.encode(), usedforsecurity=False)
        return f"{base}:{tree.hexdigest()[:12]}"

    @property
    def actor(self) -> WorkCard:
        """The Work the row's controls act on: the leading child's, when the row shows one."""
        return self.lead.card if self.lead is not None else self.card

    @property
    def old_since(self) -> datetime | None:
        """When the state it shows was read, while the Work Controller does not answer (#6699)."""
        return self.actor.old_since or self.card.old_since

    @property
    def headline(self) -> str:
        """A part can put the epic in Needs you without becoming its headline (#6238).
        Keep the collective Working summary when nobody asks (#5247)."""
        row = self.own if self.lead and self.own and self.section == NEEDS_YOU else self
        return row.attention.label if row.attention else row.status.headline

    @property
    def lead_ref(self) -> str:
        if not self.lead:
            return ""
        home = self.card.source_label.rpartition("#")[0].casefold()
        same = self.lead.card.source_label.rpartition("#")[0].casefold() == home
        return self.lead.number if same else self.lead.source

    def _named_buttons(self, controls: tuple) -> tuple:
        from .work_actions import MERGE

        if not self.lead:
            return controls
        return tuple(
            replace(
                button,
                label=f"{button.label} {self.lead_ref}",
                confirm=f"{self.actor.source_label} · {button.confirm}",
            )
            if button.action == MERGE
            else button
            for button in controls
        )

    @property
    def asked(self) -> Any:
        """The question a map's row says (#3696): its leading Work's, whose category and
        controls the row shows too. None when that one asks none."""
        if self.map is None or self.section != NEEDS_YOU:
            return None
        return next((q for q in self.map.questions if q.work_id == self.actor.work_id), None)

    @property
    def display_line(self) -> str:
        if asked := self.asked:
            return f"{self.lead_ref}: {asked.line}" if self.lead else asked.line
        return self.line

    @property
    def buttons(self) -> tuple:
        """Needs you only: the controls for the operator's current actions (#2237)."""
        from .work_actions import buttons

        return self._named_buttons(buttons(self.actor, self.attention, self.status.where_href))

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
        """The Work a swipe or the row's Finish button finishes (#4623), or "": only an Issue
        closed row whose Finish asks nothing, since that press must not answer for an open pull
        request. The actor's, as the row's own Finish."""
        from .work_attention import ISSUE_CLOSED

        if getattr(self.attention, "category", "") != ISSUE_CLOSED:
            return ""
        actor = self.actor
        held = actor.finish_held or actor.control_silent
        if not actor.awaiting_finish or held or self.finish.confirm:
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
            from .work_attention import READY_FOR_MERGE

            if self.attention and self.attention.category == READY_FOR_MERGE:
                return f"{self.lead_ref} is ready to merge"
            return f"{self.lead_ref}: {lead.line or lead.headline}"
        if self.attention is not None:
            return plain_reason(self.attention.reason)
        return self.reason

    @property
    def glyph(self) -> str:
        """Needs you only: the category's glyph, so it never rests on colour alone."""
        from .work_attention import GLYPHS

        return GLYPHS.get(self.attention.category, "") if self.attention is not None else ""

    @property
    def waits(self) -> bool:
        """Waits on something: a Controller Work's idle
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


def working_now(row: FrontRow) -> bool:
    """A row whose Work is working now (#5247): in progress and waiting on nothing, neither a
    job nor a park."""
    return row.section == IN_PROGRESS and not row.waits


def finish_only(row: FrontRow) -> bool:
    """A row that only asks to be finished: its issue closed, nothing else to do (#5247)."""
    from .work_attention import ISSUE_CLOSED

    return (
        row.section == NEEDS_YOU
        and row.attention is not None
        and row.attention.category == ISSUE_CLOSED
    )


PART_DONE, PART_YOU, PART_WORKING, PART_WAITING = "done", "you", "working", "waiting"


def part_kind(part: FrontRow, held: Collection[str] = frozenset()) -> str:
    """What an epic's part is, for every place that counts or lists parts (#6701): done, needs
    you, working or waiting. ``held`` are a map's tickets that wait on another of them, and a
    part that only asks for Finish asks the person nothing yet (#5247)."""
    if part.section == FINISHED or finish_only(part):
        return PART_DONE
    if part.section == NEEDS_YOU and part.card.work_id not in held:
        return PART_YOU
    return PART_WORKING if working_now(part) else PART_WAITING


def asking(row: FrontRow) -> tuple[FrontRow, ...]:
    """The Works that wait for the person on a Needs you row, each as its own row: a plain
    row's own, a parent's own ask and each part of it that needs you (``part_kind``)."""
    if row.own is None:
        return (row,)
    own = (row.own,) if row.own.section == NEEDS_YOU else ()
    return (*own, *(part for part in row.children if part_kind(part, row.held) == PART_YOU))


@dataclass(frozen=True)
class FrontGroup:
    """One category of Needs you in the Inbox, in ``work_attention.FRONT_ORDER``."""

    category: str
    label: str
    rows: tuple[FrontRow, ...]


def _needs_you(card: WorkCard, story: WorkStatus) -> tuple[str, str, int]:
    """(reason, action, rank) of a Work waiting on a person, or ("", "", -1) if it is not.

    A question a chat asks is the strongest, then anything else that waits on a person, then
    a problem. A Work whose issue closed waits on a person too, until someone finishes it (#2510).
    """
    if story.kind == NOT_STARTED:
        return "No agent works on this issue", "Open", 3
    if story.kind == YOUR_TURN:
        said = f": {card.said.rstrip('.')}" if card.said else ""
        return f"{STOPPED_LINE}{said}", "Open", 0
    if story.kind in {PERSON_STEPS, PERSON_WAIT}:
        return story.summary.rstrip("."), "Open", 0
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
    if story.kind == CHAT_ACTION:
        # A chat waits on a person, but not for an answer (#2224); the row never names it.
        if story.next == UNREAD_NEXT:
            return "The agent has not read your message", "Open", 0
        return "Waiting on a chat's own page", "Open", 0
    return "", "", -1


def front_row(card: WorkCard, *, current: bool) -> FrontRow:
    """Which front-page section a Work belongs in, and the one line it says there.

    ``current`` is the Work's Active classification (#2201): current evidence, never age.
    """
    story = work_status(card)
    controller = card.controller
    if is_over(card, story):
        # The section and its mark already say it finished; only a merge adds anything, and
        # never which pull requests (#3720).
        into_epic = card.stage == INTO_EPIC
        reason = (INTO_EPIC.capitalize() if into_epic else "Merged") if any_merged(card) else ""
        return FrontRow(card, story, FINISHED, reason)
    reason, action, rank = _needs_you(card, story)
    if rank >= 0:
        from .work_attention import operator_attention

        attention = operator_attention(card, story)
        return FrontRow(card, story, NEEDS_YOU, reason, action, rank, attention)
    if story.kind == CONTROLLER_UNKNOWN and controller and controller.known:
        line = "Will retry on the next scan"
    elif story.kind in _WAITS:
        # What it waits on says more than its next step (#2573).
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


@dataclass(frozen=True)
class FrontSections:
    needs_you: tuple[FrontRow, ...] = ()
    active: tuple[FrontRow, ...] = ()
    finished: tuple[FrontRow, ...] = ()
    active_more: int = 0  # Active Works past the section's display limit
    finished_more: int = 0  # finished Works whose finish time is not known yet
    quiet: int = 0  # recent Works with nothing current and nothing finished
    # Every listed Work is in one repository, so a row can say ``#n`` alone.
    one_repository: bool = True
    # Current Works waiting only on something automatic, kept out of ``active``: a job or the
    # deck's own wait (#2573).
    waiting: tuple[FrontRow, ...] = ()
    # Starred Works with nothing current and nothing finished (#4121): quiet, but still listed.
    idle: tuple[FrontRow, ...] = ()
    # Current Works a person parked until they write (#4305), kept out of ``waiting``.
    parked: tuple[FrontRow, ...] = ()
    # The ``finished`` rows listed only for their star (#4121): finished too long ago, or with
    # no known finish time, so listed as a face above the list only.
    kept: frozenset[str] = frozenset()

    @property
    def rows(self) -> tuple[FrontRow, ...]:
        """Every row the sections hold, each once."""
        return (
            *self.needs_you, *self.active, *self.waiting,
            *self.idle, *self.finished, *self.parked,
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
                self.needs_you, self.active, self.waiting,
                self.idle, self.finished, self.parked,
            )
            for row in section
            for item in (row, *row.children)
            if item.card.starred
        )

    @property
    def recent(self) -> tuple[FrontRow, ...]:
        """The Works that finished lately: ``finished`` without those only a star keeps."""
        return tuple(row for row in self.finished if row.card.work_id not in self.kept)

    @property
    def needs_you_works(self) -> tuple[FrontRow, ...]:
        """Every Work in Needs you on its own row, a parent's folded children unfolded (#3622).

        What tells a person per Work (the top bar's list, a needs-you wake-on) reads this, so a
        child's question is still its own Work's there, under its own id."""
        return tuple(item for row in self.needs_you for item in asking(row))

    @property
    def groups(self) -> tuple[FrontGroup, ...]:
        """Needs you by category, in the front page's order; each keeps Needs you's order."""
        from .work_attention import FRONT_ORDER, LABELS

        by: dict[str, list[FrontRow]] = {}
        for row in self.needs_you:
            category = row.attention.category if row.attention is not None else ""
            by.setdefault(category, []).append(row)
        known = [category for category in FRONT_ORDER if category in by]
        # A category the order does not know yet is listed last rather than dropped.
        known += [category for category in by if category not in FRONT_ORDER]
        return tuple(
            FrontGroup(category, LABELS.get(category, "Needs you"), tuple(by[category]))
            for category in known
        )


def front_sections(
    rows: Sequence[FrontRow],
    *,
    now: datetime | None = None,
    max_active: int = 20,
) -> FrontSections:
    """The rows sorted into sections, each Work once, and only then bounded.

    Needs you: the most recent Work activity first, never cut; the page groups it by
    category, and each category keeps that order (#2267). Active: the most recent Work
    activity, the first ``max_active`` listed and the rest counted.
    Finished: every one, newest first by when the Work finished (its issue's
    ``closed_at``), within ``FINISHED_SHOWN`` of ``now`` and never cut (#6268); one that
    finished before that is not called recent and is only counted as quiet. A done Work whose
    chat carried on well after it finished goes by that chat's activity instead, for both
    (#2357). A done Work whose finish time is not known yet is counted in ``finished_more``,
    never as quiet (#2226).
    The Work id breaks every tie, so a refresh with nothing new renders the same order.
    A starred Work is never cut (#4121): the page lists it in Starred
    (``FrontSections.starred``) as well as in its own group (#4745), and it takes no place
    from the bound on Active. A finished one stays however long ago it
    finished, or with no known finish time, and an open one that went quiet is listed in
    ``idle`` rather than counted; Starred alone lists those (``kept``, ``idle``), since no
    other group would.
    """

    def stamp(row: FrontRow) -> float:
        when = row.card.last_activity
        return when.timestamp() if when is not None else 0.0

    by: dict[str, list[FrontRow]] = {
        NEEDS_YOU: [], IN_PROGRESS: [], FINISHED: [], QUIET: []
    }
    if now is not None:
        # A folded Work too: Starred lists it as its own row (#6055).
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
            old = ended is not None and now is not None and now - ended > FINISHED_SHOWN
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
    parked = [row for row in active if row.parked]
    active = [row for row in active if not row.parked]
    waiting = [row for row in active if row.waits]
    active = [row for row in active if not row.waits]
    # A star is never cut from Active: its bound counts only the unstarred rows.
    active_limit = max_active + sum(1 for row in active if row.starred)
    def finished_rank(row: FrontRow) -> tuple[bool, float, str]:
        # Only a starred row can have no finish time here: it goes after those that have one.
        ended = row.finished_order
        return not row.starred, -ended.timestamp() if ended else 0.0, row.card.work_id

    finished = sorted(by[FINISHED], key=finished_rank)
    idle = sorted((row for row in by[QUIET] if row.starred), key=order)
    shown = (
        *needs, *active[:active_limit], *waiting,
        *idle, *finished, *parked,
    )
    repositories = {row.card.source_label.rpartition("#")[0].casefold() for row in shown}
    return FrontSections(
        needs_you=tuple(needs),
        active=tuple(active[:active_limit]),
        finished=tuple(finished),
        active_more=max(0, len(active) - active_limit),
        finished_more=unknown,
        quiet=len(by[QUIET]) - len(idle),
        one_repository=len(repositories) <= 1,
        waiting=tuple(waiting),
        idle=tuple(idle),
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
