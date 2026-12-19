"""One pull request head's review history, and the one answer read from it (#3957).

Each writer that sets a review record today (the router's checklist and asks, the chat
board's openings and escalations, the release's verdicts) also appends one dated event to
the deck's ``review_events`` table, keyed by the pull request (``owner/repo#n``) and its full
head commit, both lower case. ``head_review`` reads one head's events, sorted by the event's
own time and then by arrival, and lets the newest one win, so nothing ever needs clearing
and the order webhooks arrive in does not matter.

The Work's review status (``web/work_view.derived_for``), the release's pass check (#3956) and
the Work router's own bookkeeping (#3955) read it: which heads were asked about, the checklist
that waits, the ask-again caps and the base-merge carry.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Sequence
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
#: Only the GitHub check reads these three (#4152), so they stay out of ``KINDS``: a ready
#: head the check should show as waiting, a person's Handled press on its red check
#: (``data.by``), which is no pass and which nothing that merges reads, and a Re-run press the
#: router turned down, which the check says since GitHub shows a press nothing by itself.
SEEN = "seen"
HANDLED = "handled"
RERUN_REFUSED = "rerun-refused"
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
#: The deck asked the Work's agent to decide whether a mechanism that drew findings for a
#: third round stays (#4498, #5603; ``data``: ``path``, ``heads``, ``delivery``). One per pull
#: request, keyed ``mechanism:<pull>``; nothing that reads a review's state reads it.
MECHANISM = "mechanism"
#: A check run takes 65,535 characters of text; findings are kept up to here.
FINDINGS_LIMIT = 60_000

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
#: What a merged or closed pull request keeps of its history for the Work page's review
#: section (#5049): the answers, and an ask that carries the agent's note.
KEPT_KINDS = VERDICTS | {ASKED}

#: ``note(pull, head, kind, key, at=None, data=None)``: append one event; a key already
#: stored adds nothing.
Note = Callable[..., object]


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


def no_note(*_args: object, **_kwargs: object) -> None:
    """The default writer: a service built without the deck's database keeps no history."""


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


@dataclass(frozen=True)
class HeadReview:
    """What one head's history says, newest event winning.

    Times are epoch seconds. ``verdict`` is ``pass`` (``accepted`` too, with ``accepted``
    set), ``changes`` (findings too), ``no_code`` or ``escalated``; "" when none came.
    ``review_since`` is set only for an ask or a chat newer than the verdict.
    ``findings_told``: the findings reached the Work's agent (a chat owned it, and the
    message was stored). ``passed``: the head's pass stands (``standing_verdict``), the one
    answer the release merges on; a pass a review was asked for again after does not.
    """

    checklist_since: float | None = None
    review_since: float | None = None
    review_chat: str = ""
    verdict: str = ""
    verdict_at: float | None = None
    verdict_chat: str = ""
    verdict_by: str = ""
    verdict_url: str = ""
    verdict_note: str = ""
    accepted: bool = False
    findings_at: float | None = None
    findings_told: bool = False
    unstarted: bool = False
    passed: bool = False


def chat_heads(
    events: Iterable[ReviewEvent], chat_repository: str
) -> dict[int, dict[tuple[str, int], str]]:
    """Which commit each review chat in ``chat_repository`` was opened about, per pull request
    it covers, keyed by casefolded repository and number: its ``chat`` events, the newest one
    per chat and pull request (#2411, #3956)."""
    prefix = (chat_repository or "").casefold() + "#"
    found: dict[int, dict[tuple[str, int], str]] = {}
    for event in sorted(events, key=lambda event: (event.at, event.seq)):
        chat = str((event.data or {}).get("chat") or "") if event.kind == CHAT else ""
        repository, _, number = event.pull.rpartition("#")
        if chat.startswith(prefix) and chat[len(prefix) :].isdigit() and number.isdigit():
            found.setdefault(int(chat[len(prefix) :]), {})[(repository, int(number))] = event.head
    return found


#: The stamp a review chat's reviewer ends each verdict, findings or escalation comment with
#: (#4386): the round id the deck wrote into that chat's body (``chat_review.ROUND_NOTE``),
#: as typed or with its ``<`` escaped, as a quoted copy shows it.
ROUND_STAMP_RE = re.compile(r"(?:<|&lt;)!--\s*review-round:\s*(r-[0-9a-f]{12})\s*-->", re.I)


def round_stamp(text: str | None) -> str:
    """The round id a comment is stamped with, its last stamp, or "" (#4386)."""
    found = ROUND_STAMP_RE.findall(text or "")
    return found[-1].lower() if found else ""


def strip_round_stamps(text: str) -> str:
    """``text`` with every round stamp taken out, so a quote of an older round's comment never
    shows its id for a newer chat's reviewer to copy (#4386)."""
    return ROUND_STAMP_RE.sub("", text or "")


def replaced_round(events: Iterable[ReviewEvent], stamp: str, *, late_from: str = "") -> str:
    """The review chat (``owner/repo#n``) a comment stamped ``stamp`` came from, when a newer
    review chat replaced it, else "" (#4386). One review chat is open per Work at a time and a
    new one replaces the old, so a ``chat`` row naming another chat, newer than the stamped
    chat's own, at any head of the pull request (a carry may take several steps, and a base
    merge with nothing to carry links no heads), means the comment answers an old round.
    A stamp no ``chat`` row holds says nothing: the caller keeps its rules by head and time.

    ``late_from`` is the head a late ``minor`` or ``no-code`` verdict names after its fix was
    pushed (#4474): a newer chat at another head that has no answer yet does not replace it.
    That is the review the fix push started, which the late verdict may still settle."""
    stamp = (stamp or "").lower()
    if not stamp:
        return ""
    events = list(events)
    chats = [event for event in events if event.kind == CHAT]
    if late_from:
        chats = [
            event
            for event in chats
            if event.head.startswith(late_from.lower())
            or str(event.data.get("round") or "").lower() == stamp
            or answered(events, event.head)
        ]
    own = [event for event in chats if str(event.data.get("round") or "").lower() == stamp]
    if not own:
        return ""
    chat = str(own[0].data.get("chat") or "").lower()
    since = min((event.at, event.seq) for event in own)
    newer = any(
        str(event.data.get("chat") or "").lower() != chat and (event.at, event.seq) > since
        for event in chats
    )
    return chat or stamp if newer else ""


#: What a ``chat`` row's ``asked`` says when the chat was opened by a person's press or about
#: no single pull request (#4665): it asked about every pull request it lists.
ASKED_ALL = "*"


def kept_pass(events: Iterable[ReviewEvent], stamp: str, pull: str, head: str) -> str:
    """The replaced review chat (``owner/repo#n``) whose pass stamped ``stamp`` still counts for
    ``pull`` at ``head``, else "" (#4665).

    One review chat lists every open pull request of a Work, so a sibling's new commit replaces
    the chat while it is still reviewing ``pull`` at an unchanged commit. That chat's pass is
    still a full review of the commit; ``replaced_round`` alone dropped it, and the Work waited
    for a second review of the same commit. It counts only when nothing newer asked about
    ``pull`` or answered it:

    - the stamped chat's own ``chat`` row is at ``head``;
    - every newer chat's row is at ``head`` too and was opened by an ask about another pull
      request (its ``asked`` names one; none, ``ASKED_ALL`` or ``pull`` itself is an ask about
      ``pull``: a re-ask, a person's press, a chat from before the mark, a crash before the
      ``asked`` row);
    - no ``asked`` row since the stamped chat opened names another chat, or no chat at all
      (an uncertain start, a press that lost to a concurrent chat);
    - no verdict but a pass stands at ``head`` from any chat, older ones included;
    - no verdict at ``head`` is dated after the newer chat opened: that is the newer review's
      own answer, which wins (the stamped chat's own pass, delivered again, is not one).
    """
    stamp = (stamp or "").lower()
    head = (head or "").lower()
    wanted = (pull or "").casefold()
    if not stamp or len(head) < 7 or not wanted:
        return ""
    events = list(events)
    chats = [event for event in events if event.kind == CHAT]
    own = [event for event in chats if str(event.data.get("round") or "").lower() == stamp]
    if not own or not any(event.head.startswith(head) for event in own):
        return ""
    chat = str(own[0].data.get("chat") or "").lower()
    if not chat:
        return ""
    since = min((event.at, event.seq) for event in own)
    newer = [
        event
        for event in chats
        if str(event.data.get("chat") or "").lower() != chat and (event.at, event.seq) > since
    ]
    if not newer:
        return ""
    for event in newer:
        mark = str(event.data.get("asked") or "").casefold()
        if not event.head.startswith(head) or mark in ("", ASKED_ALL, wanted):
            return ""
    for event in events:
        if event.kind != ASKED or (event.at, event.seq) <= since:
            continue
        if str(event.data.get("chat") or "").lower() != chat:
            return ""
    first_newer = min((event.at, event.seq) for event in newer)
    for event in at_head(events, head):
        if event.kind not in VERDICTS:
            continue
        if event.kind == PASS and str(event.data.get("chat") or "").lower() == chat:
            continue  # this chat's own pass, delivered again
        if event.kind not in (PASS, ACCEPTED) or (event.at, event.seq) > first_newer:
            return ""
    return chat


def clip_findings(text: str) -> str:
    """Findings as kept on their event, for the GitHub check (#4152), saying when cut. A round
    stamp is taken out (#4386): a later chat quotes this text as an earlier round's."""
    text = strip_round_stamps(text or "").strip()
    if len(text) <= FINDINGS_LIMIT:
        return text
    return text[:FINDINGS_LIMIT].rstrip() + "\n\n(Cut here: the findings are longer than this.)"


def at_head(events: Iterable[ReviewEvent], head: str) -> list[ReviewEvent]:
    """The events written at ``head``, a full commit id or an abbreviation of at least 7."""
    head = (head or "").lower()
    if len(head) < 7:
        return []
    return [event for event in events if event.head.startswith(head)]


def waiting_on(events: Iterable[ReviewEvent], head: str) -> str:
    """The head whose running review ``head`` waits on (#5190), or "": its newest ``waits``
    row's, while no review was asked and no review chat opened at ``head`` after that row. Any
    real ask there (the agent's own, a Re-run, a no-verdict ask) ends the wait for good, so a
    late answer from the old round no longer counts for it."""
    here = at_head(events, head)
    waits = [event for event in here if event.kind == WAITS]
    newest = max(waits, key=lambda event: (event.at, event.seq), default=None)
    if newest is None or any(
        event.kind in (ASKED, CHAT, "dispatch", "diff_changed")
        and (event.at, event.seq) > (newest.at, newest.seq)
        for event in here
    ):
        return ""
    on = str((newest.data or {}).get("on") or "").lower()
    return on if len(on) >= 7 else ""


def stopped_round(events: Iterable[ReviewEvent]) -> bool:
    """Whether the review out on one head's ``events`` stopped short (#4422): its newest ask,
    chat, stop or resume is a stop."""
    turns = [e for e in events if e.kind in (ASKED, CHAT, STOPPED, RESUMED)]
    newest = max(turns, key=lambda event: (event.at, event.seq), default=None)
    return newest is not None and newest.kind == STOPPED


def full_head(events: Iterable[ReviewEvent], sha: str) -> str:
    """The full head among ``events`` that ``sha`` (at least 7 characters) abbreviates; "" when
    none does, or when two different heads do."""
    found = {event.head for event in at_head(events, sha)}
    return found.pop() if len(found) == 1 else ""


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


def missing_verdict_key(pull: str, head: str, request: str, generation: str) -> str:
    """Legacy closes are per head. Each managed attempt needs its own receipt."""
    key = f"closed-no-verdict:{pull}@{head}"
    return f"{key}:{request}:{generation}" if request else key


def result_key(events: Iterable[ReviewEvent], verdict: ReviewEvent) -> str:
    """Findings and the final verdict belong to the same original review round."""
    if verdict.data.get("proof") == "copy":
        return verdict.data.get("source_ask") or verdict.data["source_key"]
    asks = (e for e in events if e.kind == ASKED and e.head == verdict.head)
    latest = max(asks, key=lambda e: (e.at, e.seq), default=None)
    return latest.key if latest else verdict.key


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


def recovery_verdict(events: Iterable[ReviewEvent]) -> ReviewEvent | None:
    """Managed findings have their own delivery, independently of the verdict."""
    return standing_verdict(e for e in events if e.kind != FINDINGS or not e.data.get("request"))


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


def settled_round(events: Iterable[ReviewEvent], reviewed: str, live: str = "") -> str:
    """Why a ``changes`` or ``no-code`` verdict naming ``reviewed`` moves nothing (#4386):
    ``ACCEPTED`` or ``ASKED``, else "". A verdict answers the newest review asked at the head
    it names, never a round at another head. That round is settled when the owner accepted it
    (no review asked at ``reviewed`` since), or when a review was asked at ``live``, the head a
    base merge or doc-only push carried ``reviewed`` to, after ``reviewed``'s own newest ask:
    that review's own verdict then decides."""
    events = list(events)
    own = at_head(events, reviewed)
    verdict = standing_verdict(own)
    if verdict is not None and verdict.kind == ACCEPTED:
        return ACCEPTED
    if len(live or "") < 7 or not own or own[0].head.startswith(live.lower()):
        return ""

    def newest_ask(rows: list[ReviewEvent]) -> tuple[float, int] | None:
        return max(((e.at, e.seq) for e in rows if e.kind == ASKED), default=None)

    carried = newest_ask(at_head(events, live))
    mine = newest_ask(own)
    return ASKED if carried is not None and (mine is None or carried > mine) else ""


def answered(events: Iterable[ReviewEvent], head: str) -> bool:
    """Whether a verdict, findings or an escalation came back for ``head`` (or was carried to
    it from a head a base merge away): only then may the owner accept it as is (#3828)."""
    return newest_verdict(at_head(events, head)) is not None


#: The verdicts a person may ship anyway, leaving their findings to fix in the same Work (#4212).
SHIPPABLE = frozenset({CHANGES, FINDINGS, ESCALATED})


def shippable(events: Iterable[ReviewEvent], head: str) -> ReviewEvent | None:
    """The findings or escalation that ``head``'s review came back with, when the owner may
    ship ``head`` now and leave them to fix in the same Work (#4212); else ``None``.

    Only the newest verdict at the head, and only while no newer review was asked for: that
    review may pass, and shipping must never skip a diff the reviewer has not finished."""
    verdict = standing_verdict(at_head(events, head))
    return verdict if verdict is not None and verdict.kind in SHIPPABLE else None


def split_head(events: Iterable[ReviewEvent], live: str) -> str:
    """The earlier head that Ship now may still ship while ``live`` waits for its review
    (#4212 review): the agent pushed a fix on top of findings, and the owner may ship the
    reviewed commit in a pull request of its own. "" when ``live`` has a verdict standing
    (ship or merge it instead) or the newest head answered before it was not answered with
    findings or an escalation."""
    events = list(events)
    live = (live or "").lower()
    if len(live) < 7 or standing_verdict(at_head(events, live)) is not None:
        return ""
    newest: ReviewEvent | None = None
    for head in {event.head for event in events if not event.head.startswith(live)}:
        verdict = standing_verdict(at_head(events, head))
        if verdict is not None and (
            newest is None or (verdict.at, verdict.seq) > (newest.at, newest.seq)
        ):
            newest = verdict
    if newest is None or newest.kind not in SHIPPABLE or len(newest.head) != 40:
        return ""
    return newest.head


_NOT_A_FINDING = ("/claude", "review findings", "#", "<!--", "**review")


def first_finding(text: str, limit: int = 160) -> str:
    """The first line of findings that says something: not the command, heading or marker
    lines a reviewer's comment opens with; clipped to ``limit`` characters (#4212 D10)."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.lower().startswith(_NOT_A_FINDING):
            continue
        return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return ""


def findings_text(events: Iterable[ReviewEvent], head: str) -> tuple[str, str]:
    """``(text, url)`` of the newest findings kept at ``head``: the words the history kept, and
    the comment they were posted in; either may be empty (#4212)."""
    rows = [e for e in at_head(events, head) if e.kind in SHIPPABLE]
    text = url = ""
    for event in sorted(rows, key=lambda event: (event.at, event.seq)):
        data = event.data or {}
        text = str(data.get("text") or "").strip() or text
        url = str(data.get("url") or "").strip() or url
    return text, url


def current_checklists(events, pull, placement):
    """Keep non-checklist history intact, including when placement is unknown."""
    marks = (CHECKLIST, CHECKLIST_DONE)
    if not placement or not any(e.kind in marks for e in events):
        return events
    scope = placement(pull)
    return [e for e in events if e.kind not in marks or (scope and e.data.get("scope") == scope)]


def checklist_waits(events: Iterable[ReviewEvent]) -> bool:
    """Whether a pull request's review waits on its agent's checklist, at any head: the newest
    of its checklists, checklist-dones and asks is a checklist (#3880, #3933), and no pass was
    written at that checklist's own head after it. Such a pass (a minor or no-code fix counted
    as passed, an owner's acceptance) settles the head with no review, so nothing waits on the
    agent there: one pull request's page said its checklist waited for hours after it passed
    (#4589)."""
    events = list(events)
    marks = [e for e in events if e.kind in (CHECKLIST, CHECKLIST_DONE, ASKED)]
    newest = max(marks, key=lambda event: (event.at, event.seq), default=None)
    if newest is None or newest.kind != CHECKLIST:
        return False
    return not any(
        event.kind in (PASS, ACCEPTED)
        and event.head == newest.head
        and (event.at, event.seq) > (newest.at, newest.seq)
        for event in events
    )


def last_digest(events: Iterable[ReviewEvent]) -> tuple[str, str]:
    """``(head, digest)`` of the newest event naming the diff's review digest, or empty
    strings: the diff a later head is compared with (#3314)."""
    found = [e for e in events if str((e.data or {}).get("digest") or "")]
    newest = max(found, key=lambda event: (event.at, event.seq), default=None)
    return (newest.head, str(newest.data["digest"]).lower()) if newest else ("", "")


def same_change(events: Iterable[ReviewEvent], head: str, older: str) -> bool:
    """Whether ``head`` keeps ``older``'s verdict: the same head, or carried from it through
    base merges (``data.carried_from``), or waiting on ``older``'s running review while no
    review was asked at it (``waiting_on``, #5190); ``older`` may be a verdict's short sha
    (#3314)."""
    events = list(events)
    older, current = (older or "").lower(), (head or "").lower()
    if len(older) < 7:
        return False
    for _ in range(len(events) + 1):
        if current.startswith(older):
            return True
        current = _carried_from(events, current) or waiting_on(events, current)
        if not current:
            return False
    return False


def _carried_from(events: list[ReviewEvent], head: str) -> str:
    """The head ``head``'s verdict was carried from, or "": only while no review was asked at
    ``head`` after that carry (#5193 review). A review asked there is a round of its own,
    which no older head's answer settles, as a ``waits`` row ends at one."""
    here = at_head(events, head)
    carried = [e for e in here if (e.data or {}).get("carried_from")]
    newest = max(carried, key=lambda e: (e.at, e.seq), default=None)
    if newest is None or any(
        e.kind in (ASKED, "dispatch", "diff_changed") and (e.at, e.seq) > (newest.at, newest.seq)
        for e in here
    ):
        return ""
    return str(newest.data["carried_from"]).lower()


def passed(event: ReviewEvent | None) -> bool:
    """Whether ``event`` (``newest_verdict``'s) is a pass, the owner's acceptance included."""
    return event is not None and event.kind in (PASS, ACCEPTED)


#: A shipped head's ``fix`` when the owner chose to leave its findings as shipped (#4797):
#: no fix pull request follows, and the Work may close once its live check is verified. No
#: pull request reference looks like it.
FIX_DECLINED = "declined"

#: The note of the pass a Ship now press records (#4212).
SHIP_NOTE = "Shipped now with its findings left to fix in this Work"


def ship_pass_head(events: Iterable[ReviewEvent], head: str) -> str:
    """The head a Ship now press passed, when ``head``'s standing verdict is that pass or one
    base updates carried from it, through any number of them; else "". Such a pass counts only
    once its press finished (#4212 review): ``WorkRelease._verdict_at``, ``WorkRouter.ship_now``
    and the Work page read it by this one rule. ``carried_from`` names only the head before,
    so the chain is walked back to the press's own row, each head once."""
    events = list(events)
    verdict = standing_verdict(at_head(events, head))
    if not _ship_pass(verdict):
        return ""
    seen = {verdict.head}
    while older := str((verdict.data or {}).get("carried_from") or "").lower():
        if older in seen:
            break
        seen.add(older)
        before = standing_verdict(at_head(events, older))
        if not _ship_pass(before):
            return older  # the rows before were dropped: the head carried from is the best kept
        verdict = before
    return verdict.head.lower()


def _ship_pass(event: ReviewEvent | None) -> bool:
    return passed(event) and str((event.data or {}).get("note") or "") == SHIP_NOTE

def background_chat(events: Sequence[ReviewEvent], chat: ReviewEvent) -> bool:
    """Whether ``chat`` (a ``chat`` row among one pull request's ``events``) only listed this
    pull request as already passed while it reviewed a sibling (#3341): its head's newest
    verdict before it is a pass, with no ask between, and no ask at that head follows it
    before the next chat (a review asked for again writes its chat a moment before its ask,
    #3956 review). The rule ``head_review`` applies; the earlier-rounds list counts no such
    chat as a round of this pull request (#4208 review)."""

    def when(event: ReviewEvent) -> tuple[float, int]:
        return (event.at, event.seq)

    order = sorted(events, key=when)
    head = chat.head.lower()
    before = [e for e in order if when(e) < when(chat) and e.head.lower() == head]
    verdicts = [e for e in _unaccepted(before) if e.kind in VERDICTS]
    if not verdicts or verdicts[-1].kind not in (PASS, ACCEPTED):
        return False
    if any(e.kind == ASKED and when(e) > when(verdicts[-1]) for e in before):
        return False
    for event in order:
        if when(event) <= when(chat):
            continue
        if event.kind == CHAT:
            break
        if event.kind == ASKED and event.head.lower() == head:
            return False
    return True


def head_review(events: Iterable[ReviewEvent]) -> HeadReview:
    """The answer of one head's ``events``, whatever order they arrived in."""
    events = list(events)
    checklist = review = verdict_at = findings = None
    review_chat = verdict = chat = by = url = note = background = ""
    accepted = unstarted = told = borrowed = False
    for event in _unaccepted(events):
        data = event.data or {}
        unstarted = event.kind == UNSTARTED or (unstarted and event.kind not in KINDS)
        if event.kind == CHECKLIST:
            checklist = event.at
        elif event.kind == CHECKLIST_DONE:
            checklist = None
        elif event.kind == CHAT and verdict == PASS and review is None:
            # A chat opened at a head that already passed, with no ask since: one reviewing a
            # sibling that lists this one as already passed, which posts no verdict on it
            # (#3341). Not a review of this head until an ask follows: a review asked for again
            # writes its chat a moment before its ask (#3956 review).
            background = str(data.get("chat") or "")
            continue
        elif event.kind == WAITS:
            # Waits on an older head's running review (#5190): that review is this head's.
            checklist = None
            review = event.at
            review_chat = str(data.get("chat") or "")
            borrowed = True
        elif event.kind in (ASKED, CHAT):
            checklist = None
            review = event.at
            if borrowed:
                # A review of this head itself: the older head's chat is no longer its own.
                review_chat, borrowed = "", False
            if event.kind == CHAT:
                review_chat = str(data.get("chat") or "")
            elif background and not review_chat:
                review_chat = background
        elif event.kind in VERDICTS:
            checklist = review = None
            verdict_at = event.at
            accepted = event.kind == ACCEPTED
            verdict = {ACCEPTED: PASS, FINDINGS: CHANGES}.get(event.kind, event.kind)
            chat = str(data.get("chat") or review_chat)
            by, url, note = (str(data.get(name) or "") for name in ("by", "url", "note"))
            findings = None if verdict == PASS else event.at
            told = verdict != PASS and bool(data.get("told"))
            review_chat = background = ""
    return HeadReview(
        checklist_since=checklist,
        review_since=review,
        review_chat=review_chat if review is not None else "",
        verdict=verdict,
        verdict_at=verdict_at,
        verdict_chat=chat,
        verdict_by=by,
        verdict_url=url,
        verdict_note=note,
        accepted=accepted,
        findings_at=findings,
        findings_told=told,
        unstarted=unstarted,
        passed=passed(standing_verdict(events)),
    )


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


def merged(kept: Iterable[ReviewEvent], live: Iterable[ReviewEvent]) -> list[ReviewEvent]:
    """A pull request's kept and live rows as one history: a key taken once (the kept copy
    first), ordered by the row's own time, then arrival. A replay after the merge shows once,
    and a reopened pull request shows its old rounds and its new ones."""
    seen: set[str] = set()
    rows: list[tuple[float, int, int, ReviewEvent]] = []
    for place, events in enumerate((kept, live)):
        for event in events:
            if event.key in seen:
                continue
            seen.add(event.key)
            rows.append((event.at, place, event.seq, event))
    return [row[-1] for row in sorted(rows, key=lambda row: row[:3])]
