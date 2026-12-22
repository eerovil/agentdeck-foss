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

- ``merge`` and ``tried_ok`` on a Controller Work are its owner's press, which the Work
  Controller records (#5826). Every other press of the retired release, router and spec gate
  (``RETIRED_ACTIONS``) is refused as unavailable (#5829).
- ``start`` adds the ownership label for normal Controller intake (#5980).
- ``close`` closes the source issue, of a Work not started (#3562) or one whose merges are
  done (#4631).

``start`` and ``close`` go to GitHub as the repository owner's
non-human authority. The Poller's board commands (``/merge``, ``/claude``) were retired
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
from .work_hidden import LATER

# Presses of the retired Work release, router and spec gate (#5829): Merge when ready and its
# Withdraw (#3320), Ship now, fix later (#4212) and the final review's choices (#5670). Only
# old presses name them.
APPROVE_MERGE = "approve_merge"
WITHDRAW_MERGE = "withdraw_merge"
SHIP_NOW = "ship_now"
FINAL_ACTIONS = {
    "final_approve": "Accept and merge",
    "final_ship": "Ship now, fix later",
    "final_decline": "Keep held",
}
# It works on a Controller Work waiting for a person to try it live (#4210, #5826): records the
# result with the Work Controller.
TRIED_OK = "tried_ok"
#: Presses whose only executor was the retired Work release, router or spec gate (#5829):
#: refused as unavailable before anything is reserved or written. Merge and It works on a
#: Controller Work go to the Work Controller first (#5826); with no Controller answer they are
#: refused too, never pressed the old way.
RETIRED_ACTIONS = frozenset(
    {
        *FINAL_ACTIONS,
        APPROVE_MERGE,
        WITHDRAW_MERGE,
        APPROVE_SPEC,
        MERGE,
        RELEASE,
        SHIP_NOW,
        TRIED_OK,
    }
)
# Doesn't work: only a link to the Work's message box; what the person types reaches the agent.
TRIED_BAD = "tried_bad"
# Not a press (#5789): the deck closed the issue, as nobody tried it in time (``work_try_waits``).
TRY_TIMEOUT = "try_timeout"
WRITES = frozenset({CLOSE, MERGE, START, TRIED_OK})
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
# Take over, or Start here, on another deck's issue (#3834): its route went with the Work
# rewrite (#5829); only old presses name it.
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
    TRY_TIMEOUT: "Automatic close",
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
    CLOSE: "Close this Work's issue on GitHub?",
    MERGE: "Merge this Work? The deck checks its review and tests, then merges it.",
}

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

    ``body`` is the reason for close or the ownership label for start.
    """

    kind: str
    repository: str
    number: int
    body: str = ""

    @property
    def issue(self) -> str:
        return f"{self.repository}#{self.number}"


def plan(action: str, card: Any, attention: OperatorAttention | None) -> Step:
    """The write ``action`` makes for this Work now, or ``Refused`` saying why it may not.

    The retired presses (``RETIRED_ACTIONS``) are refused by the route before this.
    """
    if action not in WRITES:
        raise Refused("That is not a Work action.", 422)
    label = LABELS[action]
    if attention is None or action not in attention.actions:
        raise Refused(f"{label} is not offered for this Work now; nothing was sent.")
    ref = WorkRef.from_work_id(card.work_id)
    if ref is None:
        raise Refused("This Work has no GitHub issue to act on.", 422)
    if action == START and card.start_label:
        return Step("start", ref.repository, ref.number, card.start_label)
    if action == CLOSE:
        return Step("close", ref.repository, ref.number, "completed")
    raise Refused(f"{label} is not a write the deck makes.", 422)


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

    def done_before(self, when: datetime) -> bool:
        """Whether its write had ended by ``when``, so anything read after knows what it did."""
        try:
            settled = datetime.fromisoformat(self.settled_at or "")
        except ValueError:
            return False
        return (settled if settled.tzinfo else settled.replace(tzinfo=UTC)) < when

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
    ``visibility`` for Finish, which changes only this deck (#2510).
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
    #: The chat a link opens, so a desktop opens it in place (``chat_key``); and the chat a
    #: phone opens from a front-page row's link to the Work (``chat_href``), as the row does.
    chat_key: str = ""
    chat_href: str = ""
    #: Offered but not the suggested step: an Inbox card shows it small, once opened
    #: (#6067).
    quiet: bool = False


# A person's sign-off on a Work whose issue closed (#2510): this deck's record only.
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
    """Whether a Controller Work's owner blocker asks a person to try it live now (#4210,
    #5826)."""
    view = getattr(card, "controller", None)
    return view is not None and view.try_offered


CONTROLLER_TRIED = "It works"


def _label(action: str, card: Any) -> str:
    """The button's words: on a Controller Work, Tried it records the result and closes
    nothing, so it does not say close (#5826)."""
    if action == TRIED_OK and getattr(card, "controller", None) is not None:
        return CONTROLLER_TRIED
    if action == MERGE and card.controller.early_merge:
        return LABELS[APPROVE_MERGE]
    return LABELS[action]


def controller_ready(card: Any) -> str:
    """The Ready number a Controller Work's Merge press approves, "" when Merge is not its
    owner's step now (#5826)."""
    view = getattr(card, "controller", None)
    return str(view.ready_seq) if view is not None and view.press_offered else ""


def controller_buttons(card: Any) -> tuple[ActionButton, ...]:
    """A Controller Work's owner control on its front-page row (#5826): Merge for the Ready
    it shows, or It works; none while the Controller asks the owner for nothing of these."""
    if ready := controller_ready(card):
        return (ActionButton(MERGE, _label(MERGE, card), confirm=CONFIRMS[MERGE], confirmed=ready),)
    view = getattr(card, "controller", None)
    if view is not None and view.try_offered:
        return (ActionButton(TRIED_OK, CONTROLLER_TRIED),)
    return ()


def _chat_button(
    action: str, label: str, card: Any, page: bool, chat: tuple[str, str] | None
) -> tuple[ActionButton, ...]:
    """The button that opens the Work's chat, where a message to it is written (#5785).

    On the Work page it opens ``chat``, its ``(key, path)``, and is left out when the Work has
    none. A front-page row opens the Work with the chat beside it, or on a phone the chat."""
    if not page:
        href = getattr(card, "chat_href", "")
        return (ActionButton(action, label, card.href, chat_href=href),)
    return (ActionButton(action, label, chat[1], chat_key=chat[0]),) if chat else ()


def tried_buttons(
    card: Any, *, page: bool = False, chat: tuple[str, str] | None = None
) -> tuple[ActionButton, ...]:
    """Doesn't work, while a Controller Work waits for a try (#4210, #5826); else none.

    Its Needs you row already offers It works. Doesn't work opens the Work's chat, where a
    message wakes the agent.
    """
    if not tried_offered(card):
        return ()
    return _chat_button(TRIED_BAD, LABELS[TRIED_BAD], card, page, chat)


def buttons(
    card: Any,
    attention: OperatorAttention | None,
    where_href: str = "",
    *,
    page: bool = False,
    chat: tuple[str, str] | None = None,
) -> tuple[ActionButton, ...]:
    """The controls for the Work's current actions, strongest first.

    The front page's row and the Work page show the same list; ``page`` drops Inspect, which
    only opens the page it is already on.
    """
    early = page and controller_ready(card) and card.controller.early_merge
    if attention is None:
        return controller_buttons(card) if early else ()
    found: list[ActionButton] = []
    if early and MERGE not in attention.actions:
        found.extend(controller_buttons(card))
    for action in attention.actions:
        if action in WRITES:
            confirm = CONFIRMS.get(action, "")
            merged = any(output.state == "merged" for output in card.outputs)
            quiet = False
            if action == CLOSE:
                # Its merges are done (#4631): closing is the suggested step, and reopening
                # the issue undoes it. With nothing merged the work may be half done, so it
                # asks first and stays quiet (#6067).
                quiet = attention.category == UNSTARTED or not merged
                confirm = confirm if quiet else ""
            # The Ready the page shows: a press from an older page is refused (#5826).
            confirmed = controller_ready(card) if action == MERGE else ""
            label = _label(action, card)
            found.append(
                ActionButton(action, label, confirm=confirm, confirmed=confirmed, quiet=quiet)
            )
        elif action == ANSWER:
            found.extend(_chat_button(action, LABELS[action], card, page, chat))
        elif action == OPEN:
            if page and where_href and {ANSWER, CLOSE} <= set(attention.actions):
                # The You line under it links the same chat; four controls wrap on a phone
                # (#4631).
                continue
            key = chat[0] if page and chat and chat[1] == where_href else ""
            href = where_href or card.href
            if page and href == card.href:
                # It would only open the page it is on (#5899), as Inspect would.
                continue
            found.append(ActionButton(action, LABELS[action], href, chat_key=key))
        elif action == INSPECT and not page:
            found.append(ActionButton(action, LABELS[action], card.href))
        elif action == REVIEW and attention.review_url:
            found.append(ActionButton(action, LABELS[action], attention.review_url, True))
        elif action == FINISH:
            found.append(finish_button(card))
    return tuple(found)
