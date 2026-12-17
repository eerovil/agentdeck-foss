"""The Work keeper (#4865, redesigned in #5092): an hourly wake for an epic's own chat.

An epic is any Work whose issue has sub-issues. Its own chat always hears of its parts: a
part's issue closing or reopening, its pull request merging (``epic_events``, from the Work
router) and its Work asking the person (``epic_needs_messages``, from the Works overview
pass). The chat files parts itself, as ``GET /api/guide/epics`` says.

The keeper is only the hourly wake a person turns on with Start keeper: while it is on, the
sweep sends the epic's owning chat one planning message whenever that chat is idle and its
last message is an hour or more old.

What runs at the same time and what decides:

- The ``work_keepers`` row says whether the wake is on and names the on period
  (``started_at``). Start and Stop are one row write each; Stop also cancels the Work's
  wakes not yet taken for delivery, in the same transaction (``keeper_off``).
- The sweep stores a wake only in one transaction that finds the row on for the same
  period and no earlier wake of the Work unsent or in delivery (``schedule_keeper_wake``).
  Delivery claims a row under the same store lock, so a wake survives Stop only if it was
  already claimed.
- Just before claiming an unsent wake, delivery asks ``wake_wanted``: still on in that
  period, its epic's cached issue known open, its chat still the Work's owner, that chat
  idle and silent since the wake was stored. If not, it is cancelled; a wake already in
  delivery is retried under its own id.
- A wake's id names its Work, its chat and on period (a digest) and its hour, so a new
  period, a new owner or a later quiet hour can wake again after a cancel or a failure.
- The first sweep of a process cuts the old keeper chat mode over (``keeper_cut_over``),
  and each later sweep tries again until that write commits; until then ``wake_wanted``
  refuses that mode's queued messages too.
- A part's event finds its epic from the cache alone (``open_parent``), never GitHub: an
  unknown or closed epic is told nothing, and an unread parts list gives no count.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

from .providers.instructions import EPIC_RESEARCH
from .scheduled_messages import ScheduledMessage
from .work import WorkRef
from .work_keeper_store import OLD_PREFIXES, RUNNING, WAKE_PREFIX
from .work_story import NEEDS_YOU

log = logging.getLogger(__name__)

#: How often the sweep looks at every keeper.
SWEEP_EVERY = 60.0
#: How long an epic's chat stays quiet before its hourly wake.
WAKE_AFTER = timedelta(hours=1)
#: The message each chat that was a keeper leg gets once after the cut-over (#5092).
CUTOVER_PREFIX = "keeper-cutover:"

WAKE_TEXT = (
    "Hourly wake (#5092): the person turned on this epic's hourly wake, and this chat has been"
    " quiet for an hour. Measure the epic's goal against its sub-issues (`GET"
    " $AGENTDECK_URL/api/works/{path}/keeper/steps` lists them with each one's Work status;"
    " when its `parts_read` or `parts_fresh` is false, read them live first, as its `note`"
    " says),"
    " and update your plan comment on the issue."
    f" {EPIC_RESEARCH} Close the epic only once its goal is met live."
    " Where a part asks the person, recommend an answer in its box as that guide says; never"
    " answer for the person unless they told you to. Write no code yourself."
    " If nothing needs doing, reply in one line and end your turn."
)

CUTOVER_TEXT = (
    "The Work keeper changed (#5092): this chat is no longer a keeper leg, and the step route"
    " `POST $AGENTDECK_URL/api/works/{path}/keeper/steps` is gone. File parts as `GET"
    " $AGENTDECK_URL/api/guide/epics` says. First recover what the old route filed: read"
    " this issue's sub-issues and your recent issues with `gh issue list --state all --limit"
    " 50 --json number,title,body,state` (a list, not a search, so nothing lags). A part the"
    " old route filed carries the hidden line `agentdeck-keeper-step:` and the text `A step of"
    " {issue}`. Link any such open issue that is not under this issue, add the blockers its"
    " hidden `agentdeck-keeper-blocked-by:` line names first, and close all but the oldest"
    " of a part filed twice. File again only a part that none of these shows. Reply in one"
    " line and end your turn. While the person keeps the hourly wake on, the deck messages"
    " this chat after each quiet hour."
)

STOPPED_ROUTE_TEXT = (
    "the keeper step route is gone (#5092): file parts as GET $AGENTDECK_URL/api/guide/epics"
    " says, and first recover any part the old route filed (`gh issue list --state all"
    " --limit 50 --json number,title,body,state`; an old part carries the hidden line"
    " `agentdeck-keeper-step:`)"
)


def _ref(work_id: str) -> WorkRef | None:
    return WorkRef.from_work_id(work_id)


def _path(work_id: str) -> str:
    return work_id.removeprefix("github_issue:").replace("#", "/")


def continued_role(db: Any, state: Any, session: Any) -> str | None:
    """The role a continuation of ``session`` gets: a keeper leg's chat goes on as its
    Work's chat, as there is no keeper leg any more (#5092)."""
    role = getattr(session, "owned_role", None)
    return "work" if role == "keeper" else role


# --- owners -----------------------------------------------------------------------------


def owner_chat(state: Any, ref: WorkRef, projection: Any = None) -> str | None:
    """The chat owning the Work now, or None."""
    from .work_router import owner_of_issue

    owner = owner_of_issue(state, ref.repository, ref.number, projection)
    return owner[0] if owner is not None else None


def epic_owner(state: Any, work_id: str) -> str | None:
    ref = _ref(work_id)
    return owner_chat(state, ref) if ref is not None else None


def current_leg(state: Any, chat_id: str) -> Any:
    chat = state.chat_by_id(chat_id)
    leg = state.current_session_for_chat(chat) if chat is not None else None
    return leg or state.sessions.get(chat_id)


def caller_owns(state: Any, ref: WorkRef, caller_token: str) -> bool:
    """Whether ``caller_token`` is the session token of the newest leg of the chat owning
    the Work. A token, never a key: other chats can read a session key."""
    caller_key = state.session_key_for_token(caller_token) if caller_token else None
    if caller_key is None or state.chat_newest_leg_key(caller_key) != caller_key:
        return False
    chat_id = owner_chat(state, ref)
    return chat_id is not None and state.chat_identity_key(caller_key) == state.chat_identity_key(
        chat_id
    )


# --- the hourly wake -------------------------------------------------------------------


def wake_digest(keeper: Any, chat_id: str) -> str:
    """Names a wake's chat and on period in its id."""
    seed = f"{chat_id}\n{keeper.started_at.isoformat()}"
    return hashlib.sha256(seed.encode()).hexdigest()[:12]


def wake_id(keeper: Any, chat_id: str, now: datetime) -> str:
    return f"{WAKE_PREFIX}{keeper.work_id}:{wake_digest(keeper, chat_id)}:{now:%Y%m%d%H}"


def _aware(when: datetime | None) -> datetime | None:
    if when is not None and when.tzinfo is None:
        return when.replace(tzinfo=UTC)
    return when


def quiet_since(session: Any, since: datetime, state: Any = None) -> bool:
    """Idle, asking nothing, and no message after ``since``.

    Idle is the Work overview's own ``_leg_working``: a chat whose label names only a
    background command still works while a helper agent it started runs, which only the
    session presentation knows. It is read from ``state`` only for such a chat, and an
    unread one is not quiet."""
    from .models import BACKGROUND_TASK_ACTIVITY
    from .work_overview import _leg_working

    if session is None or getattr(session, "question", None):
        return False
    presentation = None
    if (
        getattr(session, "thinking", False)
        and getattr(session, "activity", None) == BACKGROUND_TASK_ACTIVITY
    ):
        try:
            presentation = state.session_presentation()
        except Exception:  # noqa: BLE001 - unread: not quiet, the next sweep reads again
            log.warning("keeper: helpers of %s unread", getattr(session, "key", ""), exc_info=True)
            return False
    if _leg_working(session, presentation):
        return False
    last = _aware(getattr(session, "last_message_at", None))
    return last is not None and last <= since


def wake_wanted(app: Any, message: ScheduledMessage, session: Any) -> bool:
    """Whether an unsent hourly wake is still to be sent (#5092): the Work's wake is still on
    in the period it was stored for, its issue is known open in the cache, its chat still owns
    the Work, and that chat is idle and sent or got no message since. The keeper chat mode's
    own messages are never sent, even before the cut-over cancels them. True for every
    other message."""
    if message.id.startswith(OLD_PREFIXES):
        return False
    if not message.id.startswith(WAKE_PREFIX):
        return True
    work_id, _, rest = message.id.removeprefix(WAKE_PREFIX).rpartition(":")
    work_id, _, digest = work_id.rpartition(":")
    ref = _ref(work_id)
    try:
        keeper = app.state.db.keeper(work_id)
        chat_id = owner_chat(app.state.app_state, ref) if ref is not None else None
    except Exception:  # noqa: BLE001 - unread: not sent; the next quiet hour wakes again
        log.warning("keeper: wake %s unread", message.id, exc_info=True)
        return False
    return (
        keeper is not None
        and keeper.state == RUNNING
        and issue_open(getattr(app.state, "issues", None), ref)
        and chat_id is not None
        and chat_id == message.chat_id
        and wake_digest(keeper, chat_id) == digest
        and quiet_since(
            session, _aware(message.created_at) or datetime.now(UTC), app.state.app_state
        )
    )


def cutover_message(keeper: Any, chat_id: str) -> ScheduledMessage:
    ref = _ref(keeper.work_id)
    issue = f"{ref.repository}#{ref.number}" if ref is not None else keeper.work_id
    text = CUTOVER_TEXT.format(path=_path(keeper.work_id), issue=issue)
    return _message(chat_id, f"{CUTOVER_PREFIX}{keeper.work_id}", text)


def held_steps(app: Any, ref: WorkRef) -> tuple[dict, ...]:
    """The Work's sub-issues as the cache holds them, fresh or not, without asking GitHub."""
    return tuple(held_sub_issues(getattr(app.state, "issues", None), ref)[0] or ())


def held_sub_issues(issues: Any, ref: WorkRef) -> tuple[tuple[dict, ...] | None, bool]:
    """The Work's held sub-issues and whether they are fresh: ``(None, False)`` when none is
    held or the read failed, which is not the same as an empty list."""
    if issues is None or not hasattr(issues, "held_sub_issues"):
        return None, False
    try:
        held, fresh = issues.held_sub_issues(ref.repository, ref.number)
    except Exception:  # noqa: BLE001 - unread is unknown, never none
        return None, False
    return (tuple(held), bool(fresh)) if held is not None else (None, False)


async def current_sub_issues(issues: Any, ref: WorkRef) -> tuple[tuple[dict, ...] | None, bool]:
    """The Work's sub-issues read from GitHub now, and whether that read happened (#5354).

    Every part event reads the list again, one GitHub call, even when the cache calls it
    fresh: the status cache marks it out of date on its own tail, which may not have reached
    this delivery yet. When that read fails, each listed part's state is taken from its own
    cached record, and the list is not fresh, so its count is said as old."""
    if issues is None:
        return None, False
    if hasattr(issues, "sub_issues_now"):
        try:
            found, fresh = await issues.sub_issues_now(ref.repository, ref.number)
        except Exception:  # noqa: BLE001 - the held list, said as old
            log.warning("keeper: re-reading %s's sub-issues failed", ref.work_id, exc_info=True)
        else:
            if fresh and found is not None:
                return tuple(found), True
    held, _ = held_sub_issues(issues, ref)
    if held is None:
        return None, False
    try:
        records = issues.cached_issues([_sub_key(sub) for sub in held])
    except Exception:  # noqa: BLE001 - the list's own states, said as old
        records = {}
    parts = []
    for sub in held:
        record = records.get(_sub_key(sub))
        state = str(record.get("state") or "").lower() if isinstance(record, dict) else ""
        parts.append({**sub, "state": state} if state in ("open", "closed") else sub)
    return tuple(parts), False


def _sub_key(sub: dict) -> tuple[str, int]:
    return (str(sub.get("repository") or "").lower(), int(sub.get("number") or 0))


def _record(issues: Any, repository: str, number: int) -> dict | None:
    try:
        return issues.cached_issues([(repository, number)]).get((repository, number))
    except Exception:  # noqa: BLE001 - unread decides nothing
        return None


def issue_state(issues: Any, ref: WorkRef) -> str | None:
    """The issue's cached state, ``"open"`` or ``"closed"``, or None when no record is held
    or the read failed (#5092): unknown is never taken as either."""
    record = _record(issues, ref.repository, ref.number) if issues is not None else None
    state = str(record.get("state") or "").lower() if isinstance(record, dict) else ""
    return state if state in ("open", "closed") else None


def issue_open(issues: Any, ref: WorkRef) -> bool:
    """Whether the issue's cached record is read and open; an unread one is not (#5092)."""
    return issue_state(issues, ref) == "open"


def open_parent(
    issues: Any, repository: str, number: int, named: tuple[str, int] | None = None
) -> str | None:
    """The Work id of the issue's parent when that parent's cached record is open (#5092):
    the parent the payload names, else the child's cached record's. Never a GitHub call, so
    an unknown or closed parent is told nothing, as the front page's tree reads it."""
    from .work_tree import parent_ref

    if issues is None:
        return None
    if named is not None:
        parent = WorkRef(str(named[0]).lower(), int(named[1]))
    else:
        parent = parent_ref(_record(issues, repository, number))
    if parent is None or (parent.repository, parent.number) == (repository.lower(), number):
        return None
    return parent.work_id if issue_open(issues, parent) else None


# --- part events ------------------------------------------------------------------------


def _message(chat_id: str, message_id: str, text: str) -> ScheduledMessage:
    now = datetime.now(UTC)
    return ScheduledMessage(id=message_id, chat_id=chat_id, text=text, due_at=now, created_at=now)


async def epic_events(
    db: Any,
    delivery: Any,
    work_of_pull: Callable[[str, int], str | None],
    parent_of: Callable[[str, int, tuple[str, int] | None], str | None],
    owner_of: Callable[[str], str | None],
    parts: Callable[[WorkRef], Any],
) -> list[ScheduledMessage]:
    """What one webhook delivery tells an epic's own chat (#4865, #5092), as messages.

    A part's issue closing or reopening, or its pull request merging, tells the chat owning
    the part's open parent, every time, with how many parts are still open. ``parent_of``
    gives the open parent's Work id from the cache (``open_parent``), given the payload's own
    link if it has one: an unknown or closed parent is told nothing, and finding it never
    reads GitHub. ``owner_of`` gives a Work's owning chat, ``parts`` a Work's sub-issues and
    whether fresh (``current_sub_issues``, maybe awaitable): the list is read again first
    (#5354), a part a current list no longer holds tells nothing, a count from a list still
    old says so, and an unread list gives no count, never none open. An
    issue closing also turns its own hourly wake off. Each id is the delivery's, so a
    delivery read twice sends once.
    """
    payload = delivery.payload
    action = payload.get("action") if isinstance(payload, dict) else None
    repository = str(delivery.stream).lower()
    issue = None
    if delivery.event == "issues" and action in ("closed", "reopened"):
        issue = payload.get("issue")
        if not isinstance(issue, dict) or not isinstance(issue.get("number"), int):
            return []
        if isinstance(issue.get("pull_request"), dict):
            return []
        child_repo, child = repository, issue["number"]
        if action == "closed":
            with contextlib.suppress(Exception):  # the sweep turns it off from the cache
                db.keeper_off(f"github_issue:{child_repo}#{child}")
            reason = issue.get("state_reason") or ""
            what = f"closed ({reason})" if reason else "closed"
        else:
            what = "reopened"
    elif delivery.event == "pull_request" and action == "closed":
        pull = payload.get("pull_request")
        if not isinstance(pull, dict) or not pull.get("merged"):
            return []
        number = payload.get("number") or pull.get("number")
        if not isinstance(number, int):
            return []
        work_repository, _, child_text = (work_of_pull(repository, number) or "").rpartition("#")
        if not child_text.isdigit():
            return []
        child_repo, child = work_repository.lower(), int(child_text)
        what = f"its pull request {repository}#{number} merged"
    else:
        return []
    parent = parent_of(child_repo, child, _parent_of_payload(issue))
    parent_ref = _ref(parent) if parent else None
    chat_id = owner_of(parent) if parent_ref is not None else None
    if parent_ref is None or not chat_id:
        return []
    found = parts(parent_ref)
    subs, fresh = await found if inspect.isawaitable(found) else found
    # The read awaited GitHub: the epic may have closed or changed chats meanwhile (#5356
    # review). Told only while it is still the same open parent with the same chat.
    if parent_of(child_repo, child, _parent_of_payload(issue)) != parent or (
        owner_of(parent) != chat_id
    ):
        return []
    # A current list without the part says it left the epic: the old epic is told nothing.
    if fresh and (child_repo, child) not in {_sub_key(sub) for sub in subs or ()}:
        return []
    still_open = {
        _sub_key(sub) for sub in subs or () if str(sub.get("state") or "").lower() != "closed"
    }
    # A current read is GitHub's word now, even on a delivery read late (a close then a
    # reopen); only a held list, said as old, takes the event's own part from its action.
    if not fresh and action == "closed" and delivery.event == "issues":
        still_open.discard((child_repo, child))
    elif not fresh and action == "reopened":
        still_open.add((child_repo, child))
    if subs is None or (not still_open and not fresh):
        left = "The deck holds no current list of its parts, so it cannot say how many are open."
        then = (
            " Read the epic's sub-issues and measure its goal against them and"
            " close the epic only once its goal is met live."
        )
    elif still_open:
        left = f"{len(still_open)} part{'s' if len(still_open) != 1 else ''} still open"
        left += (
            "."
            if fresh
            else " by the deck's last list, which may be old; read the epic's sub-issues"
            " before you rely on it."
        )
        then = " Measure the goal again and close the epic only once its goal is met live."
    else:
        left = "No part is open."
        then = " Measure the goal and close the epic only once it is met live."
    text = f"Sub-issue {child_repo}#{child} of this epic: {what}. {left}{then} {EPIC_RESEARCH}"
    return [_message(chat_id, f"epic-event:{delivery.delivery_id}:{child_repo}#{child}", text)]


def _parent_of_payload(issue: dict | None) -> tuple[str, int] | None:
    from .work_router import _api_issue

    return _api_issue(issue.get("parent_issue_url")) if isinstance(issue, dict) else None


#: How long a sub-issue's Work stays in Needs you before its epic's chat is told (#5060): a
#: turn that ended and is woken again a few seconds later (a background command finishing)
#: never needed the person, and a relay sent at once could not be taken back.
NEEDS_SETTLE = timedelta(seconds=90)


def settled(stop_row: Any, now: float, later: list[float] | None) -> bool:
    """Whether ``stop_row`` has stayed in Needs you for ``NEEDS_SETTLE`` (#5060). One not yet
    settled adds when it will be to ``later``, a time after ``now``, for the pass that tells
    it: a pass runs then, watched or not, and tells it only if it still stands."""
    due = float(getattr(stop_row, "stopped_at", 0.0) or 0.0) + NEEDS_SETTLE.total_seconds()
    if due <= now:
        return True
    if later is not None:
        later.append(due)
    return False


def asked_text(stop_row: Any, chat_id: str, epic: str = "") -> str:
    """What an epic's or keeper's chat is told of a sub-issue asking the person (#5060): the
    question, whether a box or its chat takes the answer, and to check before telling."""
    work_id = str(stop_row.work_id)
    path = work_id.removeprefix("github_issue:").replace("#", "/")
    question = str(getattr(stop_row, "reason", "") or "").strip()
    quoted = f': "{question}"' if question else ""
    page = getattr(stop_row, "page", "")
    where = f" Work page {page}." if page else ""
    head = f"Sub-issue {stop_row.issue} of this Work ({stop_row.title})"
    # Both checks read this one question by its ref, from the list this relay itself is told
    # from: the Work may ask several, each closing by itself (#5535 review 12). They count only
    # a ``complete`` read: this is sent once, and a pass whose read failed can leave one out.
    ref = relay_digest(stop_row)
    check = (
        f" Before you tell the person, read GET $AGENTDECK_URL/api/works/{path}/question: if"
        f' its `complete` is true and no `asking` entry has the `ref` "{ref}", this question no'
        " longer asks, so tell them nothing, whatever else this Work asks."
    )
    if stop_row.asks == "box":
        return (
            f"{head} asks the person in a question box{quoted}.{where}{check} Its box is the"
            f' `questions` entry with the `ref` "{ref}"; with no such entry, answer no box for'
            " it and send the person to the Work."
            + recommend(epic, work_id)
            + answer_for_owner(chat_id, work_id)
        )
    return (
        f"{head} asks the person in its own chat{quoted}.{where} No question box waits for"
        f" it.{check} When the person answers it to you (#5110), pass their answer on: POST"
        f' $AGENTDECK_URL/api/works/{path}/message with {{"text": "<their answer, said'
        f' to be theirs>", "from": "<your own session key>", "question": "{ref}"}}: the deck'
        " sends it to the chat that asked."
    )


def recommend(epic: str, work_id: str) -> str:
    """How an epic's chat shows the person its pick for a part's question box (#4980): the
    advice route, which only the epic's own chat may call, and which answers nothing."""
    if not epic:
        return ""
    path = epic.removeprefix("github_issue:").replace("#", "/")
    step = work_id.removeprefix("github_issue:")
    return (
        " If you know which option fits the epic's goal, show it in that box: PUT"
        f" $AGENTDECK_URL/api/works/{path}/keeper/advice with"
        f' {{"step": "{step}", "question_key": "<its key from question_keys>",'
        ' "option": "<an option label>", "why": "<one line>", "from":'
        ' "<your session token>"}. Use the session token from this chat\'s instructions'
        " (its \"Your own session key\" line), never the session key: a Claude chat is given a"
        " shell variable to expand, a Codex chat the token itself and no variable, so an empty"
        " variable there is not a missing token. If your instructions give no token, or a"
        " Claude chat's variable is empty, report the missing token, print no token and skip"
        " the PUT. It answers nothing: the"
        " person still picks, in that box or by telling you."
    )


def answer_for_owner(chat_id: str, work_id: str) -> str:
    """How an epic's chat may answer a sub-issue's question box for the person (#5050): only
    when the person told it to in that chat, never a risky one, through the route that marks
    the answer as given for them."""
    path = work_id.removeprefix("github_issue:").replace("#", "/")
    return (
        " Never answer it for the person unless they told you in this chat to, for this"
        " question or for this Work's sub-issues until they take it back, and never a question"
        " that merges, deploys, spends money or quota, deletes data or goes against something"
        " they chose. To answer one: read GET $AGENTDECK_URL/api/works/"
        f"{path}/question, in the `questions` entry with this question's `ref` put their"
        " answer in place of each placeholder in its answer_body, add"
        f' "for_owner_by": "{chat_id}" and POST it to $AGENTDECK_URL plus its answer_url; the'
        " deck marks it as given by this chat for them."
        " Then say in"
        " your reply which questions you answered and with what. Name each remaining choice."
        " For ordinary question boxes without secrets, point to Steps asking you in this"
        " chat for a direct click. Keep the step link as a fallback."
    )


#: The id an epic's own chat is told a sub-issue's question under (#5535): one per chat and
#: question, ``~<n>`` added once per time an unsent one was withdrawn (``untold_id``).
EPIC_ASK_PREFIX = "epic-ask:"
#: The same before #5535, keyed on the stop: only read to withdraw one still unsent.
EPIC_NEEDS_PREFIX = "epic-needs:"
#: The Needs you category an epic's chat is told of: a sub-issue asking the person.
EPIC_NEEDS_CATEGORY = "needs_answer"


def relay_digest(stop_row: Any) -> str:
    """The digest an epic relay is told under (#5535): the question's own name, so a stop
    re-dated by a flicker out of Needs answer and back (a pass that could not read the boxes)
    tells nothing new. ``relay_chat`` tells no question without one."""
    work_id = str(getattr(stop_row, "work_id", "")).casefold()
    return hashlib.sha256(f"{work_id}?{stop_row.question_key}".encode()).hexdigest()[:12]


def each_question(stops: Iterable[Any]) -> Iterator[Any]:
    """Each stop, then its Work's other questions as stops of their own (#5535 review 11):
    the relay tells and keeps each by itself."""
    for stop_row in stops:
        yield stop_row
        yield from getattr(stop_row, "also_asking", ())


def chat_digest(chat_id: str) -> str:
    """The chat a relay is told to, in its id (#5535 review): a question told to one epic
    chat does not count as told to another (its sub-issue moved, its epic changed owner)."""
    return hashlib.sha256(str(chat_id).encode()).hexdigest()[:8]


def untold_id(messages: Any, message: ScheduledMessage) -> ScheduledMessage:
    """The relay under the first of its ids not withdrawn unsent (#5535 review): a cancelled
    id is never stored again, so a question whose relay a pass withdrew while its sub-issue
    flickered out of Needs answer is told under ``<id>~1`` once it asks again."""
    base, found = message.id, message.id
    for n in count(1):
        if messages.state_of(found) != "cancelled":
            break
        found = f"{base}~{n}"
    return message if found == base else replace(message, id=found)


def relay_key_of(message_id: str) -> str:
    """``<chat digest>:<question digest>`` of an ``epic-ask:`` id, without its ``~<n>``."""
    return message_id.removeprefix(EPIC_ASK_PREFIX).partition("~")[0]


def relay_keys(
    stops: Iterable[Any],
    parents: Mapping[str, str],
    owner: Callable[[str], str | None],
    identity: Callable[[str], str] = lambda key: key,
) -> set[str]:
    """Each question asking now, as ``relay_key_of`` its relay would read (#5535 review):
    settled or not, for keeping a relay already told to that same chat."""
    by_child = {work_id.casefold(): parent for work_id, parent in parents.items()}
    keys: set[str] = set()
    for stop_row in each_question(stops):
        chat_id = relay_chat(stop_row, by_child, owner, identity)[1]
        if chat_id:
            keys.add(f"{chat_digest(chat_id)}:{relay_digest(stop_row)}")
    return keys


def needs_told(messages: Any, message: ScheduledMessage) -> bool:
    """Whether the chat was already told this question (#5028, #5535): under its own id, not
    counting one withdrawn before it was sent. A needs-you wait's own message never counts:
    it names a stop, not a question, so it could hide a second one (the owner's pick,
    Simplify, #5535 review 7). A relay from before #5535, keyed on its stop, is not read: a
    question still asking at that deploy may be told once more (the owner's pick, #5535)."""
    return messages.state_of(message.id) not in (None, "cancelled")


def relay_chat(
    stop_row: Any,
    by_child: Mapping[str, str],
    owner: Callable[[str], str | None],
    identity: Callable[[str], str] = lambda key: key,
) -> tuple[str, str | None]:
    """The open parent Work, and its owning chat an epic relay tells this stop to (#5028),
    or ``("", None)``; one test for the relay and for what it hides from the person
    (``work_view.epic_asks``, #5110), so the two cannot drift. Only a move into Needs answer
    with a recorded time (a row with none never counts as new), only a real question (a box,
    or its chat's reply ending on one, ``NeedsYouStop.asks``, #5060), only once it has a name
    (else it would be told again when it gets one: the person sees it until then, #5535
    review 18), and never to a chat that is itself one of the sub-Work's. ``by_child`` maps
    a casefolded Work id to its open parent's."""
    if getattr(stop_row, "category", "") != EPIC_NEEDS_CATEGORY:
        return "", None
    if not getattr(stop_row, "stopped_at", 0.0) or not getattr(stop_row, "asks", ""):
        return "", None
    if not getattr(stop_row, "question_key", ""):
        return "", None
    parent = by_child.get(str(getattr(stop_row, "work_id", "")).casefold())
    chat_id = owner(parent) if parent else None
    chats = tuple(getattr(stop_row, "chats", ()) or ())
    if not parent or not chat_id or chat_id in chats or identity(chat_id) in chats:
        return "", None
    return parent, chat_id


def epic_needs_messages(
    stops: Iterable[Any],
    parents: Mapping[str, str],
    owner: Callable[[str], str | None],
    identity: Callable[[str], str] = lambda key: key,
    now: float | None = None,
    later: list[float] | None = None,
) -> list[ScheduledMessage]:
    """A message to the chat owning each stop's open parent Work (#5028): an epic hears when
    a sub-issue's Work asks the person, whether a keeper runs or not, and whether the person
    has the chat open. Only a move into Needs answer with a recorded time tells, only a real
    question (a box, or its chat's reply ending on one, ``NeedsYouStop.asks``, #5060), and
    only once it settled (``settled``). ``parents`` maps a Work id to its open parent's,
    ``owner`` gives a Work's owning chat. A chat that is itself one of the sub-Work's is not
    told. Each is told once per question (``relay_digest``, #5535)."""
    now = datetime.now(UTC).timestamp() if now is None else now
    by_child = {work_id.casefold(): parent for work_id, parent in parents.items()}
    out: list[ScheduledMessage] = []
    for stop_row in each_question(stops):
        parent, chat_id = relay_chat(stop_row, by_child, owner, identity)
        if not chat_id:
            continue
        if not settled(stop_row, now, later):
            continue
        message = _message(
            chat_id,
            f"{EPIC_ASK_PREFIX}{chat_digest(chat_id)}:{relay_digest(stop_row)}",
            asked_text(stop_row, chat_id, parent) + " The deck does not show the person"
            " this question on its own: you are how they hear of it (#5110). Unless you"
            " answered it for them, end your reply with it as a question to the person,"
            " with your recommendation, and end your turn. The deck sends one message"
            " each time a sub-issue starts asking the person.",
        )
        out.append(message)
    return out


def step_view(sub: dict, work: Any = None) -> dict:
    """A part for the Keeper section: its sub-issue, and its Work's front-page ``work`` row,
    if any, which says what that Work is doing and whether it needs the person."""
    repository, number = str(sub.get("repository") or ""), sub.get("number")
    closed = str(sub.get("state") or "").lower() == "closed"
    status = getattr(work, "line", "") or getattr(getattr(work, "status", None), "headline", "")
    return {
        "issue": f"{repository}#{number}",
        "url": f"https://github.com/{repository}/issues/{number}",
        "title": str(sub.get("title") or ""),
        "closed": closed,
        "work": "" if closed else status,
        "needs_you": not closed and getattr(work, "section", "") == NEEDS_YOU,
    }


# --- the sweep ---------------------------------------------------------------------------


class KeeperService:
    """Wake each epic whose hourly wake is on once it is quiet, and turn the wake off when its
    issue closes (#5092); one per web process."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._cut_over = False

    def poke(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="work-keepers")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        while True:
            # Cleared first: a poke during the pass is then seen at once, not a minute later.
            self._wake.clear()
            try:
                self.sweep()
            except Exception:  # noqa: BLE001 - one bad pass must not end the sweep
                log.exception("keeper: a sweep failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=SWEEP_EVERY)

    def sweep(self, now: datetime | None = None) -> None:
        db = self._app.state.db
        now = now or datetime.now(UTC)
        if not self._cut_over:
            # Marked done only once it committed: a failed write is tried on the next sweep.
            self._cut_over = bool(db.keeper_cut_over())
        state = self._app.state.app_state
        projection = state.work_projection()
        for keeper in db.keepers():
            ref = _ref(keeper.work_id)
            if ref is None:
                continue
            chat_id = owner_chat(state, ref, projection)
            leg = current_leg(state, chat_id) if chat_id else None
            if leg is not None and getattr(leg, "owned_role", None) == "keeper":
                self._schedule(cutover_message(keeper, chat_id), once=True)
            if keeper.state != RUNNING:
                continue
            known = issue_state(getattr(self._app.state, "issues", None), ref)
            if known == "closed":
                try:
                    db.keeper_off(keeper.work_id)
                except sqlite3.Error:
                    # Still on: the next sweep tries again, and the epic wakes nobody now.
                    log.warning("keeper: %s closed; turning its wake off failed", keeper.work_id)
                else:
                    log.info("keeper: %s closed; its hourly wake is off", keeper.work_id)
                continue
            if known is None:  # unread: stays on, and the next sweep reads it again
                continue
            if chat_id and quiet_since(leg, now - WAKE_AFTER, state) and not self._queued(chat_id):
                message = _message(
                    chat_id,
                    wake_id(keeper, chat_id, now),
                    WAKE_TEXT.format(path=_path(keeper.work_id)),
                )
                if db.schedule_keeper_wake(keeper.work_id, keeper.started_at, message):
                    log.info("keeper: woke %s's chat after a quiet hour", keeper.work_id)
                    messages = getattr(self._app.state, "scheduled_messages", None)
                    if messages is not None:
                        messages.note_stored()

    def _schedule(self, message: ScheduledMessage, once: bool = False) -> None:
        messages = getattr(self._app.state, "scheduled_messages", None)
        if messages is None:
            return
        try:
            if not (once and messages.exists(message.id)):
                messages.schedule(message)
        except Exception:  # noqa: BLE001 - sent on a later sweep
            log.warning("keeper: %s not sent", message.id, exc_info=True)

    def _queued(self, chat_id: str) -> bool:
        """Whether a message already waits for the chat: a wake then waits a quiet hour."""
        messages = getattr(self._app.state, "scheduled_messages", None)
        try:
            return messages is not None and any(
                row.state == "scheduled" for row in messages.visible(chat_id)
            )
        except Exception:  # noqa: BLE001 - unread: no wake this sweep
            return True
