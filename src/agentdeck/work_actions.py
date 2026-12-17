"""What the operator may do to a Work from its row or its page (#2237).

``work_attention`` names the decision a Work waits on and lists the action ids it allows. This
is the other half: what each write action does, spelled out as constants, and the one rule
that decides whether it may run. The Work action route (``POST /works/{id}/action``) is the
only caller that writes; nothing here touches GitHub.

**Only what the Work offers right now.** The route recomputes the Work's operator attention
when the press arrives and refuses any action that is not in that list. A row that was
rendered a minute ago, a replayed form or a hand-made request can therefore do nothing the
Work does not offer at that moment, and a Work that needs nobody offers nothing.

**What each action does:**

- ``merge`` is the deck's own release of a Work it runs (``work_release``, #2895).
- ``start`` adds the repository's ownership label to an issue no agent works on (#3558), so
  its Poller or the deck starts a Work on it as on any labelled issue.
- ``close`` closes the source issue, of a Work not started (#3562) or one whose merges are
  done (#4631); ``chatgpt_review`` and ``agent_review`` are
  ``chat_review.open_review``, the review chat the chat board already opens.
- ``approve_merge`` is Merge pressed before the Work is ready (#3320): the deck merges once the
  review passes the same diffs and the tests are green; ``withdraw_merge`` takes it back.
  Unlike the rest, both are offered from the release's own state (``approval_refusal``).

``close`` and the reviews, which carry no one's authority, go to GitHub as the repository
owner's non-human authority. The Poller's board commands (``/merge``, ``/claude``) were retired
with its cards (#2895, #3025).

Every write is reserved by its client action id before it is made and never repeated on an
uncertain answer: see the ``work_actions`` table in ``db.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from .work import WorkRef
from .work_attention import (
    AGENT_REVIEW,
    ANSWER,
    APPROVE_SPEC,
    CHATGPT_REVIEW,
    CLOSE,
    FINISH,
    HIDE,
    INSPECT,
    LINKS,
    MERGE,
    OPEN,
    RELEASE,
    REVIEW,
    START,
    UNSTARTED,
    OperatorAttention,
)
from .work_hidden import LATER, UNHIDE

# The actions the deck makes itself, in no particular order.
# Merge when ready and its Withdraw (#3320).
APPROVE_MERGE = "approve_merge"
WITHDRAW_MERGE = "withdraw_merge"
APPROVAL_ACTIONS = frozenset({APPROVE_MERGE, WITHDRAW_MERGE})
# Ship now, fix later (#4212): merge a pull request its review sent back with findings, and
# leave those findings to this same Work's next pull request.
SHIP_NOW = "ship_now"
# Pressed again at once without the recent-press guard: Merge when ready and Withdraw refuse
# a repeat themselves (#3320), and a second Ship now joins the press still running or answers
# from the deck's record, so it never ships twice (#4558). Each press still has its own id.
# Approve spec too: its message row, one per spec, refuses a repeat (#5383), and a new spec
# posted within the window is not an old double tap.
FINAL_ACTIONS = {
    "final_approve": "Accept and merge",
    "final_ship": "Ship now, fix later",
    "final_decline": "Keep held",
}
REPEAT_SAFE_ACTIONS = APPROVAL_ACTIONS | FINAL_ACTIONS.keys() | {SHIP_NOW, "release", APPROVE_SPEC}
# Works, close on a Work waiting for a person to try it live (#4210): closes its issue, records
# the live check as verified and finishes the Work, in one press with no confirm. Offered from
# the Work's own state (``derived.kind == "try_wait"``), not from Needs you.
TRIED_OK = "tried_ok"
# Release an epic (#5261): on an ``epic-branch`` epic the deck releases, open the release pull
# request in every code repository where ``epic/<n>`` is ahead; they merge as the Work's pull
# requests, all once every one is ready, and the press is their Merge, which every release waits
# for (#5260). A repeat is safe: it finds the open ones, and a released epic says so.
# Doesn't work: only a link to the Work's message box; what the person types reaches the agent.
TRIED_BAD = "tried_bad"
#: The comment the issue gets when Works, close closes it.
TRIED_COMMENT = "Tried live by a person and it works; closed from AgentDeck's Works, close."
WRITES = frozenset(
    {
        *FINAL_ACTIONS,
        AGENT_REVIEW,
        APPROVE_MERGE,
        APPROVE_SPEC,
        CHATGPT_REVIEW,
        CLOSE,
        MERGE,
        RELEASE,
        SHIP_NOW,
        START,
        TRIED_OK,
        WITHDRAW_MERGE,
    }
)
# A side chat started from the Work's page (#2388). Its press is reserved in the same store,
# so a replay of its action id answers with that press, but it has its own route, not
# ``/action``, and is never one of the Work's offered actions.
NEW_CHAT = "new_chat"
# The side chat of a working Work (#4199): a copy of its working chat to ask questions in.
# Reserved in the same store, so a replay answers with that press, and the Work's newest done
# one is the side chat a later press carries on. Its own route, never an offered action.
SIDE_CHAT = "side_chat"
# A new Work filed from the deck (#2415): reserved in the same store under the press's id, so a
# replay answers with what that press did. Its ``work_id`` is ``new-work:<owner/repo>``, since
# the Work it starts has no issue number until the press makes one.
NEW_WORK = "new_work"
# Take over, or Start here, on another deck's issue (#3834): reserved in the same store, but
# its own route (``/works/{id}/take-over``), since the Work is not this deck's to offer it.
TAKE_OVER = "take_over"

LABELS = {
    MERGE: "Merge",
    APPROVE_MERGE: "Merge when ready",
    WITHDRAW_MERGE: "Withdraw",
    SHIP_NOW: "Ship now",
    RELEASE: "Release",
    **FINAL_ACTIONS,
    # No longer offered (#5670): only old presses name them.
    "allow_review": "Allow one more review",
    "final_grant": "Allow one more review",
    APPROVE_SPEC: "Approve spec",
    # The Poller's board commands, retired with its cards (#3025): only old presses name them.
    "resolve": "Resolve",
    "retry": "Retry",
    "rebase": "Rebase",
    "fix": "Fix findings",
    "verify": "Verify",
    "continue": "Continue work",
    AGENT_REVIEW: "Agent review",
    CHATGPT_REVIEW: "ChatGPT review",
    CLOSE: "Close issue",
    # No longer offered (#5707): only old presses name them.
    "pause": "Pause",
    "resume": "Resume",
    START: "Start agent",
    TRIED_OK: "Works, close",
    TRIED_BAD: "Doesn't work",
    HIDE: "Hide",
    UNHIDE: "Bring back",
    LATER: "Later",
    FINISH: "Finish",
    NEW_CHAT: "New chat",
    SIDE_CHAT: "Side chat",
    NEW_WORK: "New work",
    TAKE_OVER: "Take over",
    **LINKS,
}

# The presses that cannot be taken back ask first.
CONFIRMS = {
    # On a project that merges by itself this is the one time a person looks before code
    # ships (#5383).
    APPROVE_SPEC: "Approve this spec? Its agent starts building it.",
    CLOSE: "Close this Work's issue on GitHub?",
    MERGE: "Merge this Work? The deck checks its review and tests, then merges it.",
    APPROVE_MERGE: (
        "Approve merging this Work at its current diff? The deck merges once its review passes"
        " and its tests are green. Any change to the diff clears this."
    ),
    RELEASE: (
        "Release this epic? The deck opens a release pull request in every repository where"
        " its epic branch is ahead and none is open yet, and merges them one after another"
        " once every one is reviewed and green. Pressed during the review, it approves the"
        " diffs as they are now: a later fix needs a new press."
    ),
    SHIP_NOW: (
        "Ship this Work as it is? The deck merges it once its tests are green, with no new"
        " review. The Work stays open to fix the review's findings in a new pull request."
    ),
}

#: Merge on a Work whose last review's findings were all fixed (#5738).
FINAL_CONFIRM = (
    "Merge this Work? The last review's findings were fixed, and no one has reviewed the fixes."
    " The deck checks its tests, then merges it."
)

# A second press of the same action on the same Work inside this window is refused unless the
# first is known to have failed: a second one is a double tap or a "did that work?".
RECENT_ACTION_S = 300.0


class Refused(Exception):
    """An action that must not run, in words for the person who pressed it."""

    def __init__(self, text: str, status: int = 409) -> None:
        super().__init__(text)
        self.text = text
        self.status = status


@dataclass(frozen=True)
class Step:
    """The one external write an action makes.

    ``kind`` is ``close`` (the source issue, with ``body`` as the close reason),
    ``add_label`` (``body`` is the ownership label that starts an agent, #3558),
    ``chatgpt_review``, ``agent_review``, ``deck_merge`` (the deck's own release, #2895) or
    ``deck_withdraw`` (a Merge press taken back, #3320).
    """

    kind: str
    repository: str
    number: int
    body: str = ""
    # A ``chatgpt_review``'s open pull requests as ``owner/repo#n``, so the chat lists each
    # one even where GitHub links none of them to the issue (#2637).
    pulls: tuple[str, ...] = ()
    # A ``close``'s comment on the issue, posted with the close (#4210); "" for none.
    comment: str = ""

    @property
    def issue(self) -> str:
        return f"{self.repository}#{self.number}"


def plan(
    action: str,
    card: Any,
    attention: OperatorAttention | None,
    *,
    deck_release: bool = False,
    approval: str = "",
    shippable: Sequence[str] = (),
    confirmed: str = "",
) -> Step:
    """The write ``action`` makes for this Work now, or ``Refused`` saying why it may not.

    ``deck_release`` is the deck's own release taking this Work (#2895): only then is Merge a
    ``deck_merge`` step. ``approval`` is the release's ``approval`` for it (#3320).
    ``shippable`` are the open pull requests Ship now, fix later may ship (#4212), and
    ``confirmed`` the ``pull@head`` its confirm showed the findings of: only those ship.
    """
    if action not in WRITES:
        raise Refused("That is not a Work action.", 422)
    label = LABELS[action]
    if action == RELEASE:
        why = release_refusal(card, deck_release)
        if why:
            raise Refused(f"{label} is not offered for this Work now: {why} Nothing was sent.")
        ref = WorkRef.from_work_id(card.work_id)
        if ref is None:
            raise Refused("This Work has no GitHub issue to act on.", 422)
        return Step("epic_release", ref.repository, ref.number)
    if action == SHIP_NOW:
        why = ship_now_refusal(card, deck_release, shippable)
        if why:
            raise Refused(f"{label} is not offered for this Work now: {why} Nothing was sent.")
        ref = WorkRef.from_work_id(card.work_id)
        if ref is None:
            raise Refused("This Work has no GitHub issue to act on.", 422)
        # Each pull request ships only at the head whose findings the confirm showed (#4212
        # review): one that came to stand at findings since, or moved, is asked about again.
        current = ship_targets(card, shippable)
        shown = set(confirmed.casefold().split())
        unshown = [target.rpartition("@")[0] for target in current if target not in shown]
        if unshown:
            raise Refused(
                f"{label} was not sent: the findings of {', '.join(unshown)} changed since the"
                " page showed them. Read them on the page now and press again."
            )
        return Step("deck_ship_now", ref.repository, ref.number, pulls=current)
    if action in {APPROVE_MERGE, WITHDRAW_MERGE}:
        why = approval_refusal(action, card, attention, approval)
        if why:
            raise Refused(f"{label} is not offered for this Work now: {why} Nothing was sent.")
        ref = WorkRef.from_work_id(card.work_id)
        if ref is None:
            raise Refused("This Work has no GitHub issue to act on.", 422)
        if action == APPROVE_MERGE:
            # ``fresh``: refused by the release while a press already stands (#3320 review).
            return Step("deck_merge", ref.repository, ref.number, "fresh")
        return Step("deck_withdraw", ref.repository, ref.number)
    if action in FINAL_ACTIONS:
        ref = WorkRef.from_work_id(card.work_id)
        rows = getattr(card.derived, "final_reviews", ())
        for row in rows:
            offer = row.get("offer", "")
            if not ref or confirmed != f"{row['ref']}|{row['generation']}|{offer}":
                continue
            if action == "final_ship" and not any(r.get("open") for r in rows):
                continue
            # A hold may still become a merge; a merge is final, and a hold is not held twice.
            final = {"approve", "decline"} if action == "final_decline" else {"approve"}
            if offer and all(
                r.get("offer") == offer and r.get("decision") not in final for r in rows
            ):
                return Step(action, ref.repository, ref.number, confirmed)
        raise Refused("The review changed. Read the latest findings on this Work.")
    if action == APPROVE_SPEC:
        derived = getattr(card, "derived", None)
        rev = getattr(derived, "spec_rev", "") if derived is not None else ""
        if attention is None or APPROVE_SPEC not in attention.actions or not rev:
            raise Refused(
                f"{label} was not sent: this Work no longer waits for its spec's approval."
            )
        if confirmed.strip() != rev:
            raise Refused(
                f"{label} was not sent: a newer spec was posted since this card was drawn."
                " Read it and press again."
            )
        ref = WorkRef.from_work_id(card.work_id)
        if ref is None:
            raise Refused("This Work has no GitHub issue to act on.", 422)
        return Step("approve_spec", ref.repository, ref.number, rev)
    if action == TRIED_OK:
        if not tried_offered(card):
            raise Refused(f"{label} is not offered for this Work now; nothing was sent.")
        ref = WorkRef.from_work_id(card.work_id)
        if ref is None:
            raise Refused("This Work has no GitHub issue to act on.", 422)
        return Step("close", ref.repository, ref.number, "completed", comment=TRIED_COMMENT)
    if action == MERGE and getattr(card, "epic_release", False):
        raise Refused("An epic merges by Release, not Merge; nothing was sent.")
    testing_merge = action == MERGE and testing_offered(card)
    if not testing_merge and (attention is None or action not in attention.actions):
        raise Refused(f"{label} is not offered for this Work now; nothing was sent.")
    ref = WorkRef.from_work_id(card.work_id)
    if ref is None:
        raise Refused("This Work has no GitHub issue to act on.", 422)
    token = final_token(card) if action == MERGE else ""
    if action == MERGE and confirmed != token:
        # The press and the card must name the same final offer, or both none (#5738): a press
        # for an offer is never the ordinary Merge, and no kept offer is approved from here.
        raise Refused("The review changed. Read the latest findings on this Work.")
    if token:
        return plan("final_approve", card, attention, confirmed=token)
    if action == MERGE:
        if deck_release:
            return Step("deck_merge", ref.repository, ref.number)
        raise Refused("The deck does not release this Work; nothing was sent.")
    if action == START:
        # The repository's ownership label: its Poller or the deck starts a Work on it (#3558).
        return Step("add_label", ref.repository, ref.number, card.start_label)
    if action == CLOSE:
        return Step("close", ref.repository, ref.number, "completed")
    if action in {CHATGPT_REVIEW, AGENT_REVIEW}:
        # The review chat covers the whole Work (#2637): the issue and every open pull request,
        # in this repository or another, so none of them is a reason to refuse or to review a
        # pull request on its own any more (#2234, #2395). Agent review is the same chat with a
        # Claude reviewer started on it at once, whose verdict the deck's release accepts (#2736).
        pulls = tuple(
            f"{output.repository}#{output.number}" for output in card.outputs if not output.settled
        )
        return Step(action, ref.repository, ref.number, pulls=pulls)
    raise Refused(f"{label} is not a write the deck makes.", 422)  # pragma: no cover


def approval_refusal(
    action: str, card: Any, attention: OperatorAttention | None, approval: str
) -> str:
    """Why Merge when ready or Withdraw is not offered now, or "" when it is (#3320).

    Only on a Work the deck releases, on a project that does not merge on its own, while a pull
    request is open and the Work is not already Ready for merge (its Merge shows then).
    Withdraw only while a press stands, which is cleared once its pull requests merge.
    """
    from .work_release import MERGE_APPROVED, MERGE_OFFERED

    if approval not in {MERGE_OFFERED, MERGE_APPROVED}:
        return "the deck does not hold this Work's merges for a person."
    if not any(output.is_open for output in getattr(card, "outputs", ())):
        return "it has no open pull request."
    if action == WITHDRAW_MERGE:
        return "" if approval == MERGE_APPROVED else "no Merge approval stands."
    if getattr(card, "epic_release", False):
        return "it is an epic, so Release is offered instead."
    if approval == MERGE_APPROVED:
        return "Merge is already approved."
    if attention is not None and MERGE in attention.actions:
        return "it is ready, so Merge is offered instead."
    if testing_offered(card):
        # In testing (#5225): its pull request is ready, and its row offers Merge itself.
        return "it is in testing, so Merge is offered instead."
    if getattr(getattr(card, "derived", None), "tester", ""):
        # A person tests it (#5109) and the agent works on what they found: Merge when ready
        # would merge the fix before they see it, so it waits until it is In testing again.
        return "a person is testing it; Merge waits until the test is over."
    return ""


def merge_approval_control(
    card: Any, attention: OperatorAttention | None, approval: str
) -> ActionButton | None:
    """The Work page's Merge when ready, or Withdraw while a press stands (#3320)."""
    for action in (APPROVE_MERGE, WITHDRAW_MERGE):
        if not approval_refusal(action, card, attention, approval):
            return ActionButton(action, LABELS[action], confirm=CONFIRMS.get(action, ""))
    return None


def ship_now_refusal(card: Any, deck_release: bool, shippable: Sequence[str]) -> str:
    """Why Ship now, fix later is not offered now, or "" when it is (#4212).

    Only on a Work the deck releases, and only while one of its open pull requests stands at
    findings or an escalation of its review with no newer review running (``shippable``, read
    from the review history by ``review_history.shippable``).
    """
    if not deck_release:
        return "the deck does not release this Work."
    finals = getattr(getattr(card, "derived", None), "final_reviews", ())
    if finals:
        return "its final review decides the merge."  # offered there, with its risks (#5670)
    if getattr(getattr(card, "derived", None), "shared_review", False):
        return "its pull requests are reviewed together."  # no single pass merges it (#5658)
    if not shippable:
        return "no open pull request stands at review findings."
    return ""


def ship_targets(card: Any, shippable: Sequence[str]) -> tuple[str, ...]:
    """``pull@head`` of each open pull request in ``shippable``, at the head the card read, or
    at the earlier head a ``pull@head`` entry names: the reviewed commit a fix was pushed on
    top of, which ships in a pull request of its own (#4212 review)."""
    split = dict(entry.lower().partition("@")[::2] for entry in shippable if "@" in entry)
    found = []
    for output in getattr(card, "outputs", ()):
        pull = f"{output.repository}#{output.number}".lower()
        if pull in split:
            found.append(f"{pull}@{split[pull]}")
        elif pull in shippable and output.head:
            found.append(f"{pull}@{output.head.lower()}")
    return tuple(found)


def ship_now_control(
    card: Any,
    deck_release: bool,
    shippable: Sequence[str],
    findings: Sequence[tuple[str, str]] = (),
) -> ActionButton | None:
    """The Work page's Ship now, beside its findings (#4212); its confirm names every pull
    request it ships with the first line of its findings (``findings``, ``(pull, line)``), so
    the owner sees all that ships unfixed (D10), and the press posts the heads it showed."""
    if ship_now_refusal(card, deck_release, shippable):
        return None
    lines = dict(findings)
    shown = []
    for entry in shippable:
        pull, _, head = entry.partition("@")
        line = lines.get(pull) or "its findings kept no words; read them on its pull request"
        # A fix was pushed on top: the reviewed commit ships in a pull request of its own.
        where = f" (at {head[:12]}, in a new pull request; the fix stays in {pull})" if head else ""
        shown.append(f"{pull}{where}: {line}")
    confirm = CONFIRMS[SHIP_NOW]
    if len(shown) == 1:
        confirm += f"\n\nThe findings start: {shown[0]}"
    else:
        confirm += f"\n\nIt ships {len(shown)} pull requests with their findings:\n"
        confirm += "\n".join(f"- {line}" for line in shown)
    return ActionButton(
        SHIP_NOW,
        LABELS[SHIP_NOW],
        confirm=confirm,
        confirmed=" ".join(ship_targets(card, shippable)),
    )


def release_refusal(card: Any, deck_release: bool) -> str:
    """Why Release is not offered on this Work now, or "" when it is (#5261): only on an epic
    labelled ``epic-branch`` that the deck releases, that has not finished and whose button is
    not Merge for now (``WorkFacts.epic_merges``). Whether its parts are done and which
    repositories are ahead is the press's own check, on GitHub."""
    from .epic_branch import LABEL

    if LABEL not in {str(label).casefold() for label in getattr(card, "labels", ())}:
        return f"it is not labelled {LABEL}."
    if not deck_release:
        return "the deck does not release this Work."
    if getattr(card, "finished_at", None) is not None:
        return "it has finished."
    return getattr(card, "epic_merges", "")


def release_control(card: Any, deck_release: bool) -> ActionButton | None:
    """The epic's Release beside the Work page's headline (#5261)."""
    if release_refusal(card, deck_release):
        return None
    return ActionButton(RELEASE, LABELS[RELEASE], confirm=CONFIRMS[RELEASE])


@dataclass(frozen=True)
class WorkActionPress:
    """One press, and what became of it.

    ``outcome`` stays ``None`` while the write is in flight and when it ended without proof
    either way: that press may have landed, so it counts as sent and is never repeated.
    """

    action_id: str
    work_id: str
    action: str
    reserved_at: str
    settled_at: str | None = None
    outcome: str | None = None
    result: str = ""

    @property
    def sent(self) -> bool:
        return self.outcome != "failed"

    @property
    def reserved(self) -> datetime | None:
        try:
            when = datetime.fromisoformat(self.reserved_at)
        except ValueError:
            return None
        return when if when.tzinfo is not None else when.replace(tzinfo=UTC)

    def age_s(self, now: datetime | None = None) -> float:
        """Seconds since the press, or infinity for a timestamp that will not parse."""
        when = self.reserved
        if when is None:
            return float("inf")
        return ((now or datetime.now(UTC)) - when).total_seconds()

    @property
    def label(self) -> str:
        return LABELS.get(self.action, self.action)

    @property
    def state(self) -> str:
        """``sent``, ``failed``, or ``uncertain`` for a press with no proof either way."""
        if self.outcome == "done":
            return "sent"
        return "failed" if self.outcome == "failed" else "uncertain"


def recent_press(
    presses: tuple[WorkActionPress, ...],
    action: str,
    *,
    now: datetime | None = None,
    window_s: float = RECENT_ACTION_S,
) -> WorkActionPress | None:
    """The newest press of ``action`` inside the window that did not fail, if any."""
    candidates = [
        press
        for press in presses
        if press.action == action and press.sent and press.age_s(now) < window_s
    ]
    return max(candidates, key=lambda press: press.reserved_at) if candidates else None


@dataclass(frozen=True)
class ActionButton:
    """One control for one action id: a form posting it, or a link when ``href`` is set.

    ``route`` is the Work route the form posts to: ``action`` for the writes above,
    ``visibility`` for Hide and Bring back, which change only this deck (#2238).
    """

    action: str
    label: str
    href: str = ""
    external: bool = False
    confirm: str = ""
    route: str = "action"
    #: What the press confirms, posted with it so the route can tell a stale confirm from a
    #: current one: Finish's open pull requests (#3187).
    confirmed: str = ""


# Hide and Bring back: this deck's own display preference, never a write (``work_hidden``).
HIDE_BUTTON = ActionButton(HIDE, LABELS[HIDE], route="visibility")
BRING_BACK = ActionButton(UNHIDE, LABELS[UNHIDE], route="visibility")
# A finished Work's Archive is the same deck-only hide, offered off Recently finished (#2254).
ARCHIVE_BUTTON = ActionButton(HIDE, "Archive", route="visibility")
# A person's sign-off on a Work whose issue closed (#2510): this deck's record only, like Hide.
FINISH_BUTTON = ActionButton(FINISH, LABELS[FINISH], route="visibility")


def finish_button(card: Any) -> ActionButton:
    """Finish, asking once first when a registered pull request is still open (#3187).

    Finishing leaves that pull request alone, so the question names it.
    """
    opened = [o for o in getattr(card, "outputs", ()) if o.is_open]
    if not opened:
        return FINISH_BUTTON
    return replace(
        FINISH_BUTTON,
        confirm=finish_question(opened),
        confirmed=" ".join(output.label for output in opened),
    )


def finish_question(opened: Sequence[Any]) -> str:
    """``store#3593 is still open. Finish anyway?`` for a Work's open pull requests."""
    names = ", ".join(output.label.rpartition("/")[2] for output in opened)
    verb = "is" if len(opened) == 1 else "are"
    return f"{names} {verb} still open. Finish anyway?"


START_BUTTON = ActionButton(START, LABELS[START])
# Star and Unstar (#3116): this deck's record only, so they post to their own route.
STAR = "star"
UNSTAR = "unstar"
STAR_BUTTON = ActionButton(STAR, "☆ Star", route="star")
UNSTAR_BUTTON = ActionButton(UNSTAR, "★ Starred", route="star")


def star_control(card: Any) -> ActionButton:
    """The Work page's Star, or Unstar on a starred Work (#3116)."""
    return UNSTAR_BUTTON if getattr(card, "starred", False) else STAR_BUTTON


def finish_control(card: Any, attention: OperatorAttention | None) -> ActionButton | None:
    """The Work page's own Finish while its issue is closed and its actions offer none (#3187).

    A pull request still open reads first, so Finish is not among its actions; it stays
    reachable here, and asks before it finishes.
    """
    if not getattr(card, "awaiting_finish", False) or getattr(card, "finish_held", ""):
        return None
    if attention is not None and FINISH in attention.actions:
        return None
    return finish_button(card)


def tried_offered(card: Any) -> bool:
    """Whether the Work waits for a person to try it live now (#4210)."""
    return getattr(getattr(card, "derived", None), "kind", "") == "try_wait"


def final_token(card: Any) -> str:
    """The final offer a Merge on this card approves, or "" when its Merge is the ordinary one
    (#5738). The button carries it, so a press from an old page is refused."""
    derived = getattr(card, "derived", None)
    if not getattr(derived, "final_clear", False):
        return ""
    row = derived.final_reviews[0]
    return f"{row['ref']}|{row['generation']}|{row['offer']}"


def testing_offered(card: Any) -> bool:
    """Whether the Work is In testing now (#5225): ready for merge and handed to a person to
    test, so it has its own front-page group whose row offers Merge."""
    derived = getattr(card, "derived", None)
    return getattr(derived, "kind", "") == "testing" and getattr(derived, "pr", None) is not None


def tried_buttons(card: Any, *, page: bool = False) -> tuple[ActionButton, ...]:
    """Works, close and Doesn't work, while the Work waits for a try (#4210); Merge while it is
    In testing (#5225); else none.

    Works, close asks nothing first, as the owner chose: a wrong close is undone by reopening
    the issue. Doesn't work opens the message box, whose message wakes the agent.
    """
    if testing_offered(card):
        merge = RELEASE if getattr(card, "epic_release", False) else MERGE
        token = final_token(card) if merge == MERGE else ""
        confirm = FINAL_CONFIRM if token else CONFIRMS[merge]
        return (ActionButton(merge, LABELS[merge], confirm=confirm, confirmed=token),)
    if not tried_offered(card):
        return ()
    href = "#work-message" if page else f"{card.href}#work-message"
    return (
        ActionButton(TRIED_OK, LABELS[TRIED_OK]),
        ActionButton(TRIED_BAD, LABELS[TRIED_BAD], href),
    )


def buttons(
    card: Any,
    attention: OperatorAttention | None,
    where_href: str = "",
    *,
    page: bool = False,
    hidden: bool = False,
) -> tuple[ActionButton, ...]:
    """The controls for the Work's current actions, strongest first.

    The front page's row and the Work page show the same list; ``page`` drops Inspect, which
    only opens the page it is already on, and a Work already ``hidden`` does not offer Hide
    again: where it is shown, it offers ``BRING_BACK`` instead (#2238).
    """
    if attention is None:
        return ()
    found: list[ActionButton] = []
    for action in attention.actions:
        if action in WRITES:
            confirm = CONFIRMS.get(action, "")
            merged = any(output.state == "merged" for output in card.outputs)
            if action == CLOSE and attention.category != UNSTARTED and merged:
                # Its merges are done (#4631): reopening the issue undoes it. With nothing
                # merged the work may be half done, so it asks first.
                confirm = ""
            confirmed = ""
            if action == APPROVE_SPEC:
                # The spec this card shows: a press from it refuses once a newer one is up.
                confirmed = getattr(getattr(card, "derived", None), "spec_rev", "")
            elif action == MERGE and (confirmed := final_token(card)):
                confirm = FINAL_CONFIRM
            found.append(
                ActionButton(action, LABELS[action], confirm=confirm, confirmed=confirmed)
            )
        elif action == ANSWER:
            href = "#work-message" if page else f"{card.href}#work-message"
            # Only a question is answered; a deck-run Work's stopped, died, closed or merged
            # turn is started again by a message (#2944). Read from the derived kind, since a
            # stopped turn is in Needs answer too (#2956).
            derived = getattr(card, "derived", None)
            asks = derived is None or getattr(derived, "kind", "") in {"question", "asked_in_chat"}
            label = LABELS[action] if asks else "Message"
            found.append(ActionButton(action, label, href))
        elif action == OPEN:
            if page and where_href and {ANSWER, CLOSE} <= set(attention.actions):
                # The You line under it links the same chat; four controls wrap on a phone
                # (#4631).
                continue
            found.append(ActionButton(action, LABELS[action], where_href or card.href))
        elif action == INSPECT and not page:
            found.append(ActionButton(action, LABELS[action], card.href))
        elif action == REVIEW and attention.review_url:
            found.append(ActionButton(action, LABELS[action], attention.review_url, True))
        elif action == HIDE and not hidden:
            found.append(HIDE_BUTTON)
        elif action == FINISH:
            found.append(finish_button(card))
    return tuple(found)
