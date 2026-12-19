"""What a person is asked for on a Work, in one of eight words-first categories (#2236).

A small reading laid over the technical status (``work_story.work_status``), never a
replacement for it: the status says what the Work is doing and why, and this says which of
the operator's few decisions it is waiting on. The front page's Needs you rows and the Work
page read the same ``operator_attention``, so the two cannot name a Work's wait differently.

Nothing is stored and nothing schedules on it. Whether a Work needs a person at all is still
``work_story``'s answer (``_needs_you``); this only sorts the Works it already put there, so
anything the deck moves on by itself stays out by construction (#2235). The category is picked
from facts, never from a label: ``WorkStatus.kind`` for the kind of human attention, and the
Work Controller's view of a Work it runs.

Actions are data here. Each category lists the action ids it allows, in order; the Work
action endpoint (``work_actions``, #2237) is what may perform the ones that write, and only
while the Work still lists them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .work_overview import WorkCard
from .work_story import (
    CHAT_ACTION,
    CHAT_QUESTION,
    CHAT_STOPPED,
    CONTROLLER_OWNER,
    DONE,
    MERGE_BLOCKED,
    NOT_STARTED,
    WorkStatus,
    _needs_you,
    close_offered,
    waiting_attention,
)

# The categories, in the operator's words.
READY_FOR_MERGE = "ready_for_merge"
NEEDS_ANSWER = "needs_answer"
NEEDS_REVIEW = "needs_review"
NEEDS_RETRY = "needs_retry"
RELEASE_BLOCKED = "release_blocked"
WORK_ERROR = "work_error"
# The issue closed, by a merge or a person on GitHub, and nobody has finished the
# Work on the deck yet (#2510): a Work is over only when a person says so.
ISSUE_CLOSED = "issue_closed"
# An open issue no agent works on (#3558): a person starts one, or handles it themselves.
UNSTARTED = "unstarted"
# The Work Controller waits for the owner to try the merged change live (#5826).
TRY_LIVE = "try_live"
# ``work_actions.TRIED_OK``, which imports this module: the press that says it works.
TRIED_OK = "tried_ok"

LABELS = {
    READY_FOR_MERGE: "Ready for merge",
    NEEDS_ANSWER: "Needs answer",
    NEEDS_REVIEW: "Needs review",
    NEEDS_RETRY: "Needs retry",
    RELEASE_BLOCKED: "Release blocked",
    WORK_ERROR: "Work error",
    ISSUE_CLOSED: "Issue closed — finish it?",
    UNSTARTED: "Not started",
    TRY_LIVE: "Try it live",
}

# Action ids. The link ones only open a page; the rest write, and none of them is performed
# here.
ANSWER = "answer"
OPEN = "open"
INSPECT = "inspect"
REVIEW = "review"
MERGE = "merge"
# An epic's Merge (#5261): shown in its place on an epic the deck releases (#5269).
RELEASE = "release"
CLOSE = "close"
AGENT_REVIEW = "agent_review"
CHATGPT_REVIEW = "chatgpt_review"
FINISH = "finish"
# Approve spec (#5383): a posted spec waiting for its approval, approved from the deck.
APPROVE_SPEC = "approve_spec"
# Adds the repository's ownership label to a Work's issue, so an agent starts on it (#3558).
START = "start"

LINKS = {ANSWER: "Answer", OPEN: "Open", INSPECT: "Inspect", REVIEW: "Review"}

# The front page's Needs you groups, most needing the owner first (#3818, replacing #3578's
# order of a Work's life): a question, a merge or review, a stopped Run, then the quick
# tidy-ups below Working now. Each has a glyph so the category never rests on colour alone.
FRONT_ORDER = (
    NEEDS_ANSWER,
    READY_FOR_MERGE,
    TRY_LIVE,
    NEEDS_REVIEW,
    RELEASE_BLOCKED,
    NEEDS_RETRY,
    WORK_ERROR,
    ISSUE_CLOSED,
    UNSTARTED,
)
# Where each group sits among the front page's other groups (#3818), one keyed part each, the
# page's order being ``start``, ``release``, ``stuck``, Working now, ``cleanup``, then Waiting,
# Live checking and Recently finished. A category not named here is clean-up.
FRONT_PLACES = {
    NEEDS_ANSWER: "start",
    NEEDS_RETRY: "stuck",
    WORK_ERROR: "stuck",
    NEEDS_REVIEW: "release",
    RELEASE_BLOCKED: "release",
    READY_FOR_MERGE: "release",
    TRY_LIVE: "release",
    ISSUE_CLOSED: "cleanup",
    UNSTARTED: "cleanup",
}
# Every Needs you group is a live part of its own, named by its category (#5131), so a desktop
# can draw each as a column; a place is a section holding its groups' parts. A category the
# order does not know is drawn in the last part.
PLACE_GROUPS = {
    place: tuple(c for c in FRONT_ORDER if FRONT_PLACES.get(c, "cleanup") == place)
    for place in ("start", "release", "stuck", "cleanup")
}
# The Needs you groups each count in the front page's top line adds up (#5324), in the page's
# order: the count's link goes to the first of them shown, so it lands where the count starts.
SUMMARY_GROUPS = {
    key: tuple(c for c in FRONT_ORDER if c in members)
    for key, members in (
        ("merge", {READY_FOR_MERGE}),
        ("stuck", {NEEDS_RETRY, RELEASE_BLOCKED, WORK_ERROR}),
        ("cleanup", {ISSUE_CLOSED}),
        ("answer", {NEEDS_ANSWER}),
        ("review", {NEEDS_REVIEW}),
    )
}
GLYPHS = {
    READY_FOR_MERGE: "↑",
    NEEDS_ANSWER: "?",
    NEEDS_REVIEW: "◐",
    NEEDS_RETRY: "↻",
    RELEASE_BLOCKED: "⊘",
    WORK_ERROR: "!",
    ISSUE_CLOSED: "☐",
    UNSTARTED: "○",
    TRY_LIVE: "◇",
}
# A short line beside a group's header, where the label alone does not say why a Work is there.
NOTES = {
    NEEDS_RETRY: "stopped; nothing restarts it on its own",
    UNSTARTED: "no agent label; start one or handle it yourself",
}

# Why a Work in Needs retry is there because AgentDeck broke, not because the work did (#2888).
# A failed test run, a conflict and asked-for changes are ordinary outcomes and carry none.
BUG_CHAT_STOPPED = "chat_stopped"
# The Deckhand causes that mean a chat's turn died or failed, rather than ended quietly.
_CHAT_ERRORS = frozenset({"died_mid_turn", "turn_failed"})


@dataclass(frozen=True)
class OperatorAttention:
    """The one decision a Work waits on, and what the operator may do about it.

    ``reason`` is one factual line, "" when the category says it all. ``actions`` are the
    allowed action ids, strongest first. ``target`` names the
    branch its pull requests merge into, only when that is not ``master``, and
    ``review_url`` is the pull request the ``review`` action opens.
    """

    category: str
    reason: str
    actions: tuple[str, ...]
    target: str = ""
    review_url: str = ""
    # Set only when the Work waits here because AgentDeck broke (#2888): the cause it is
    # reported under, one of the ``BUG_*`` names, a refused start's carrying the refusal.
    bug: str = ""

    @property
    def label(self) -> str:
        return LABELS[self.category]


def _open_outputs(card: WorkCard) -> list:
    return [output for output in card.outputs if not output.settled]


def _review_url(card: WorkCard) -> str:
    return next((output.url for output in _open_outputs(card)), "")


def operator_attention(card: WorkCard, story: WorkStatus) -> OperatorAttention | None:
    """Which decision the Work waits on, with Close issue where it is offered (#4631).

    That is once its merges are done, or with none to make. It replaces Finish, which is
    refused while the issue is open.
    """
    attention = _attention(card, story)
    if attention is not None and getattr(card, "finish_held", ""):
        # A part is finished after its epic's release and its live check (#5269).
        kept = tuple(action for action in attention.actions if action != FINISH)
        attention = replace(attention, actions=kept)
    if attention is None or CLOSE in attention.actions or not close_offered(card):
        return attention
    kept = tuple(action for action in attention.actions if action != FINISH)
    return replace(attention, actions=(*kept, CLOSE))


def _attention(card: WorkCard, story: WorkStatus) -> OperatorAttention | None:
    """Which decision the Work waits on, or None when it needs nobody.

    ``story`` is ``work_status(card)``. Every Work ``work_story`` puts in Needs you gets
    exactly one category; one that fits none of the known shapes is a Work error rather than
    a guess.
    """
    row_reason, _, rank = _needs_you(card, story)
    if rank < 0:
        return None
    target = ", ".join(card.targets)
    url = _review_url(card)

    def made(category: str, reason: str, *actions: str) -> OperatorAttention:
        return OperatorAttention(category, reason, tuple(actions), target, url)

    if story.kind == NOT_STARTED:
        # Close issue for one a person handled themselves or does not want done (#3562).
        # Not Start (#5826): the Work Controller's intake starts every labelled issue, and the
        # retired Start press only refuses (#5829).
        return made(UNSTARTED, row_reason, OPEN, CLOSE)
    if getattr(card, "controller", None) is not None and story.kind == CONTROLLER_OWNER:
        return _controller(card, row_reason, made)
    if (
        story.tone == DONE
        and card.awaiting_finish
        and not any(output.is_open for output in card.outputs)
    ):
        # Its issue closed; only a person's Finish lets it go (#2510). With a pull request
        # still open, that pull request's state reads first (#3187).
        return made(ISSUE_CLOSED, "Merged" if _merged_any(card) else "", FINISH, ANSWER)

    waiting = waiting_attention(card)
    controlled = _controller_extra(card)
    # A chat's wait keeps the row's own reason, which never names the chat (#2224).
    if story.kind == CHAT_QUESTION and controlled:
        first = next(item for item in waiting if item.asks)
        answer = ANSWER if first.answered_by_message else OPEN
        return made(NEEDS_ANSWER, row_reason, *controlled, answer)
    if story.kind == CHAT_ACTION and controlled:
        return made(NEEDS_ANSWER, row_reason, *controlled, OPEN)
    if story.kind == CHAT_QUESTION:
        first = next(item for item in waiting if item.asks)
        return made(NEEDS_ANSWER, row_reason, ANSWER if first.answered_by_message else OPEN)
    if story.kind == CHAT_ACTION:
        return made(NEEDS_ANSWER, row_reason, OPEN)
    if story.kind == CHAT_STOPPED:
        failed = any(item.cause in _CHAT_ERRORS for item in waiting)
        return _bug(made(NEEDS_RETRY, row_reason, INSPECT), BUG_CHAT_STOPPED if failed else "")
    if story.kind == MERGE_BLOCKED:
        # Nothing in the deck can start another team's CI; the pull request is where to look.
        return made(RELEASE_BLOCKED, row_reason, REVIEW, INSPECT)
    return made(WORK_ERROR, story.summary.rstrip("."), INSPECT)


def _controller_extra(card: WorkCard) -> tuple[str, ...]:
    """The owner's Controller control kept beside a chat's open question (#5826): the
    question keeps its own path, and Merge or It works stays offered while it is asked."""
    view = getattr(card, "controller", None)
    if view is None:
        return ()
    if view.press_offered:
        return (MERGE,)
    if view.try_offered:
        return (TRIED_OK,)
    return ()


def _controller(card: WorkCard, row_reason: str, made) -> OperatorAttention:
    """The category of a Work the Work Controller waits on the owner for (#5826). Merge only
    for its Merge press of the Ready the page shows, Tried it only for a live try; any other
    owner blocker opens the Work, where its blockers are listed."""
    view = card.controller
    if view.press_offered:
        return made(READY_FOR_MERGE, row_reason, MERGE, OPEN)
    if view.try_offered:
        return made(TRY_LIVE, row_reason, TRIED_OK, OPEN)
    return made(RELEASE_BLOCKED, row_reason, OPEN)


def _bug(attention: OperatorAttention, cause: str) -> OperatorAttention:
    """``attention`` carrying the bug it is reported under, if any (#2888)."""
    if not cause or attention.category != NEEDS_RETRY:
        return attention
    return replace(attention, bug=cause)


def _merged_any(card: WorkCard) -> bool:
    return any(output.state == "merged" for output in card.outputs)
