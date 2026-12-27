"""The review history written before the Work rewrite (#3957, #6096).

Nothing adds rows to ``review_events`` any more: the Work Controller keeps its reviews in its
own store. The old rows stay, and the failed-test notice still reads them
(``pending_direct_finding``). A running runtime may be older than this file and imports that
function late, so removing it needs a runtime restart first.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field

#: The review checklist was sent to the Work's agent (``data.covered``: none was sent, as a
#: checklist for an older head of the same pull request still waited).
CHECKLIST = "checklist"
#: The agent said it went through the checklist.
CHECKLIST_DONE = "checklist_done"
#: The deck asked for a review of the head (``data``: ``again``, ``note``, ``digest``).
ASKED = "asked"
#: A review chat was opened about the head (``data.chat``: ``owner/repo#n``).
CHAT = "chat"
#: Verdicts. ``accepted`` is the owner settling the findings with no code change: a pass.
PASS = "pass"
CHANGES = "changes"
NO_CODE = "no_code"
FINDINGS = "findings"
ESCALATED = "escalated"
ACCEPTED = "accepted"
#: The backstop started the ready head and nothing started.
UNSTARTED = "unstarted"
#: A review chat at the head was labelled ``blocked`` or ``needs-more-info`` while open: its
#: reviewer stopped with no verdict (``data``: ``chat``, ``label``, ``said``, the chat's newest
#: comment), and ``resumed`` when the label came off again. Only the check reads them (#4422).
STOPPED = "stopped"
RESUMED = "resumed"
#: A head pushed while an older head's review ran, whose diff the router proved only a base
#: merge away from it (#5190; ``data``: ``on``, the head whose review it waits on, ``chat``,
#: that review's chat, ``digest``, ``via``, the head it was compared with). No ask: that
#: review's answer counts for it (``waiting_on``) until a review is asked at it.
WAITS = "waits"

KINDS = frozenset(
    {
        CHECKLIST,
        CHECKLIST_DONE,
        ASKED,
        CHAT,
        PASS,
        CHANGES,
        NO_CODE,
        FINDINGS,
        ESCALATED,
        ACCEPTED,
        UNSTARTED,
        WAITS,
    }
)
#: The events that answer a review, newest first wins.
VERDICTS = frozenset({PASS, CHANGES, NO_CODE, FINDINGS, ESCALATED, ACCEPTED})
#: The GitHub check that shows a pull request's review (#4152). It mirrors the review history
#: and is no CI result, so every read of a commit's CI leaves it out: the public copy's too,
#: because a colleague's deck sees this check on the pull requests it merges.
CHECK_NAME = "AgentDeck review"
#: The check suite GitHub makes for that check run is named by the App that wrote it.
_DECK_APP_PREFIX = "agentdeck-"


def deck_check(name: object) -> bool:
    """Whether a check run called ``name`` is the deck's own review check."""
    return isinstance(name, str) and name.casefold() == CHECK_NAME.casefold()


def deck_check_delivery(event: str, payload: dict) -> bool:
    """Whether a ``check_run`` or ``check_suite`` delivery is about that check, not about CI."""
    run = payload.get(event)
    if not isinstance(run, dict):
        return False
    if event == "check_run":
        return deck_check(run.get("name"))
    app = run.get("app")
    slug = app.get("slug") if isinstance(app, dict) else ""
    return event == "check_suite" and str(slug or "").startswith(_DECK_APP_PREFIX)


@dataclass(frozen=True)
class ReviewEvent:
    pull: str
    head: str
    at: float
    kind: str
    key: str
    data: dict = field(default_factory=dict)
    seq: int = 0


@dataclass(frozen=True)
class ShippedHead:
    """A pull request shipped at ``head`` with its review findings left to fix in the same
    Work, the one of issue ``work`` (``owner/repo#n``); kept after the merge (#4212).
    ``shipped`` is when its review counted as passed (0 while the press is unfinished: then
    it did not ship). ``fix`` is the pull request that fixes those findings, "" until the
    agent names one; the Work's issue stays open until it merges (#4212 review)."""

    pull: str
    head: str
    work: str = ""
    at: float = 0.0
    shipped: float = 0.0
    fix: str = ""


#: What a review round answers short of a pass. One dated after the owner accepted that round,
#: with no ask between, is the same round's late word, never a new hold (#4069, #4386).
ROUND_ANSWERS = frozenset({FINDINGS, ESCALATED, CHANGES, NO_CODE})


def _unaccepted(events: Iterable[ReviewEvent]) -> list[ReviewEvent]:
    """``events`` in time order, less the findings, escalations and ``changes`` or ``no-code``
    verdicts of a round the owner already accepted: one dated after an ``accepted`` row with
    no ask between (#4069). The owner may accept on the escalation's own comment, minutes
    before the chat board writes the same escalation from its chat's closing line, and that
    copy must not undo the pass. Nor may the reviewer's own ``/reviewed no-code`` line, which
    lands seconds after its findings comment the owner accepted (#4386).
    An acceptance made while a newer review is out ends no round: that review's findings
    count."""
    kept: list[ReviewEvent] = []
    accepted: set[str] = set()  # per head: a pull request's whole history may be read
    waiting: set[str] = set()  # heads with an ask nothing has answered yet
    for event in sorted(events, key=lambda event: (event.at, event.seq)):
        if event.kind == ASKED:
            accepted.discard(event.head)
            waiting.add(event.head)
        elif event.kind == ACCEPTED:
            if event.head not in waiting:
                accepted.add(event.head)
        elif event.head in accepted and event.kind in ROUND_ANSWERS:
            continue
        elif event.kind in VERDICTS:
            waiting.discard(event.head)
        kept.append(event)
    return kept


def newest_verdict(events: Iterable[ReviewEvent]) -> ReviewEvent | None:
    """The newest verdict among ``events`` (by its own time, then arrival), or ``None``; the
    findings or escalation of a round already accepted do not count (``_unaccepted``)."""
    verdicts = [event for event in _unaccepted(events) if event.kind in VERDICTS]
    return max(verdicts, key=lambda event: (event.at, event.seq), default=None)


def standing_verdict(events: Iterable[ReviewEvent]) -> ReviewEvent | None:
    """The newest verdict among one head's ``events``, or ``None`` once a review was asked for
    after it: that review's own verdict is awaited, so its pass does not stand (#3956 review).
    The one rule the release and the Work card both read. A chat alone is not an ask: one that
    lists an already passed pull request beside others posts no verdict on it (#3341)."""
    events = list(events)
    if any(event.kind in ("dispatch", "diff_changed") for event in events):
        return None
    verdict = newest_verdict(events)
    if verdict and any(
        e.kind in ("held_link", "invalid_link")
        and e.seq > verdict.seq
        and e.data.get("original") in VERDICTS
        for e in events
    ):
        return None
    if verdict is not None and any(
        event.kind == ASKED and (event.at, event.seq) > (verdict.at, verdict.seq)
        for event in events
    ):
        return None
    return verdict


def pending_direct_finding(events: Iterable[ReviewEvent], head: str) -> ReviewEvent | None:
    """One finding from the current request on this exact commit, never a carried answer."""
    here = sorted((e for e in events if e.head == head), key=lambda e: (e.at, e.seq))
    verdict = standing_verdict(here)
    if verdict is None or verdict.kind not in (FINDINGS, CHANGES, NO_CODE):
        return None

    # A changes verdict can follow a separate findings comment. Walk back only to
    # this request, without borrowing text or a URL from a previous round.
    finding = None
    chats = set()
    for event in reversed(here):
        if "carried_from" in event.data:
            return None
        if event.kind == ASKED:
            # A Work page press writes ASKED before CHAT, the router writes it
            # after. Only the request's own chat may intervene.
            if chats and chats != {event.data.get("chat")}:
                return None
            return finding
        if event.kind == CHAT:
            chat = event.data.get("chat")
            if not chat:
                return None
            chats.add(chat)
        elif event.kind == FINDINGS:
            if finding is None:
                finding = event
        elif event.kind in (CHANGES, NO_CODE):
            continue
        elif event.kind in KINDS or event.kind in (STOPPED, RESUMED):
            return None
    return None


#: A shipped head's ``fix`` when the owner chose to leave its findings as shipped (#4797):
#: no fix pull request follows, and the Work may close once its live check is verified. No
#: pull request reference looks like it.
FIX_DECLINED = "declined"

def head_digest(repository: str, number: int, head: str) -> str:
    """The review digest of a pull request whose diff GitHub will not serve (#3804).

    Over 20,000 lines GitHub refuses the diff for good, so no digest of its content can exist,
    and a clean review used to dead-end: no verdict could be posted or checked, and a Merge
    press was refused too. A head names the diff exactly (its base's later commits are not
    ancestors of it, so the merge base stays put), so this pins the verdict to that one commit
    instead. Unlike a content digest it carries over to no other head: a push, or a base
    merged in, needs a new review. Retargeting the pull request to another base branch keeps
    the head and changes the diff; that rare case is not caught.
    """
    ref = f"{repository}#{number}".lower()
    return hashlib.sha256(f"head-v1\n{ref}\n{head.lower()}".encode()).hexdigest()
