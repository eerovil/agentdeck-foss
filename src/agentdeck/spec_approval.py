"""Approve spec, pressed on a Work waiting for its spec's approval (#5383).

A spec-only Work's agent posts its spec on the issue and waits (#3247). The Inbox card, the
front-page row and the Work page offer **Approve spec**; one press makes one write: a message
stored for the Work's own chat in the scheduled-message table, which asks the agent to take the
spec-only label off, leave a one-line trace on the issue and build that spec. The deck itself
writes nothing to GitHub, so no crash can leave the label gone with the agent never told.

**The message row is the approval.** Its id names the Work, the spec comment and a digest of the
body the card was drawn from, and an attempt number. The card stops asking while the newest
attempt for the spec it shows is waiting, being sent, sent, or failed in a way that may have
reached the agent. Only a row proven not sent (failed or cancelled while it still waited in the
store) lets the card ask again, and the next press stores the next attempt, a new row,
so an old row's delivery fence is never re-armed. Two presses at once store one row
(``INSERT OR IGNORE`` under the same id). The press record (``work_actions``) is only a receipt.

**Checks before it counts.** The press reads GitHub live and stores nothing unless the issue is
open, still carries the label and no paused or parked label, no open pull request names it, and
the spec comment is unchanged and still the newest comment; a failed read refuses. Before the
row is handed to the chat (``still_wanted``, waiting and recovered rows alike) the deck checks
the same chat still owns the Work, it is not paused, and its cached spec is the same. On
receipt the agent asks the deck once more whether it still owns the Work (``claim``), checks
the issue itself, and only then acts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .scheduled_messages import (
    ATTACHMENTS_LOST_REASON,
    HOLD_EXPIRED_REASON,
    QUESTION_GONE_REASON,
    QUESTION_TAKEN_REASON,
    SPEC_APPROVAL_PREFIX,
    ScheduledMessage,
)
from .work import WorkRef

log = logging.getLogger(__name__)

PREFIX = SPEC_APPROVAL_PREFIX
#: The reasons a row is failed with while it still waits in the store, never handed to a
#: runtime (``fail_waiting_scheduled_message``). Every other failure came after the hand-over
#: began (a runtime error, a cancelled turn, a stale recovered row) and may have reached the
#: agent, so it is never a reason to send again.
UNSENT_REASONS = frozenset(
    {HOLD_EXPIRED_REASON, ATTACHMENTS_LOST_REASON, QUESTION_GONE_REASON, QUESTION_TAKEN_REASON}
)
#: The most attempts read for one spec; past it the spec reads as approved and is not offered.
MAX_ATTEMPTS = 20
GH_TIMEOUT_S = 15.0

#: What the newest attempt for one spec says.
NONE = "none"  # no row, or the newest proven not sent: the card asks
APPROVED = "approved"  # waiting, being sent or sent
UNSURE = "unsure"  # failed in a way that may have reached the agent


def revision(comment_id: int, body: str) -> str:
    """The spec's identity: its comment and a digest of the body read."""
    text = body.replace("\r\n", "\n").strip()
    return f"{comment_id}-{hashlib.sha256(text.encode()).hexdigest()[:16]}"


def attempt_id(work_id: str, rev: str, attempt: int) -> str:
    return f"{PREFIX}{work_id}@{rev}:{attempt}"


def parse(message_id: str) -> tuple[str, str, int] | None:
    """``(work id, revision, attempt)`` of an approval row's id, else ``None``."""
    if not message_id.startswith(PREFIX):
        return None
    head, _, attempt = message_id.removeprefix(PREFIX).rpartition(":")
    work_id, _, rev = head.rpartition("@")
    if not work_id or not rev or not attempt.isdigit():
        return None
    return work_id, rev, int(attempt)


def proven_unsent(row: ScheduledMessage) -> bool:
    """Whether the row is known never to have reached the agent: failed while it still waited,
    or cancelled while it waited (no reason) or after such a failure. A failed row a person
    removed keeps its reason, so one that may have been sent stays unsure."""
    reason = row.reason or ""
    if row.state == "cancelled":
        return not reason or reason in UNSENT_REASONS
    return row.state == "failed" and reason in UNSENT_REASONS


@dataclass(frozen=True)
class Standing:
    state: str
    next_attempt: int
    row: ScheduledMessage | None = None


def standing(load: Callable[[str], ScheduledMessage | None], work_id: str, rev: str) -> Standing:
    """What the newest attempt row for this spec says, read with ``load`` (by id)."""
    last: ScheduledMessage | None = None
    attempt = 1
    while attempt <= MAX_ATTEMPTS:
        row = load(attempt_id(work_id, rev, attempt))
        if row is None:
            break
        last = row
        attempt += 1
    if last is None:
        return Standing(NONE, 1)
    if attempt > MAX_ATTEMPTS:
        return Standing(APPROVED, attempt, last)
    if proven_unsent(last):
        return Standing(NONE, attempt, last)
    if last.state == "failed":
        return Standing(UNSURE, attempt, last)
    return Standing(APPROVED, attempt, last)


def loader(messages: Any) -> Callable[[str], ScheduledMessage | None]:
    """The row reader of the scheduled-message service. A failed read raises rather than
    reading as no row (#5227): every caller then refuses or hides the button. With no store
    nothing was ever stored, so nothing is read."""
    store = getattr(messages, "_store", None)
    read = getattr(store, "load_scheduled_message", None)
    if read is None:
        return lambda _id: None

    def load(message_id: str) -> ScheduledMessage | None:
        return read(message_id, strict=True)

    return load


def message_text(
    ref: WorkRef,
    url: str,
    comment_id: int,
    updated_at: str,
    message_id: str,
    label: str,
    paused_label: str = "paused",
) -> str:
    issue = f"{ref.repository}#{ref.number}"
    claim = f"$AGENTDECK_URL/api/works/{ref.repository}/{ref.number}/approve-spec/claim"
    return (
        f"AgentDeck: a person pressed Approve spec on AgentDeck for the spec of issue {issue}: "
        f"{url} (comment {comment_id}, updated_at {updated_at}).\n\n"
        "Before you touch anything, check that it still holds:\n"
        f"1. `curl -s -X POST {claim} -H 'Content-Type: application/json' -d "
        f'\'{{"id": "{message_id}", "from": "<your session key>"}}\'` answers '
        '`"go": true` (this chat still runs the Work and it is not paused).\n'
        f"2. On GitHub, issue {issue} is open, still carries the `{label}` label and no "
        f"`{paused_label}`, `paused` or `parked` label, has no open pull request for it, "
        "the spec comment's "
        f"`updated_at` is still {updated_at}, and no comment came after it.\n\n"
        f"If all of it holds: remove the `{label}` label, post one short comment on the issue "
        "saying the spec was approved by a person's press on AgentDeck, then build that spec "
        "as an ordinary Work. If the label is already off and you are already building this "
        "spec, carry on and do nothing more. If anything else differs, build nothing and ask "
        "the owner in your question box what changed."
    )


async def _read_json(argv: list[str], repository: str) -> Any:
    from . import gh_cli

    code, out = await gh_cli.run(argv, timeout=GH_TIMEOUT_S, repo=repository)
    if code != 0:
        raise OSError(f"gh exited {code}")
    return json.loads(out.decode("utf-8", "replace") or "null")


@dataclass(frozen=True)
class Live:
    url: str
    updated_at: str


class NotEligible(Exception):
    """The live read refuses the approval, in words for the person who pressed."""


def _names_issue(pull: dict, number: int) -> bool:
    words = f"{pull.get('title') or ''}\n{pull.get('body') or ''}"
    head = str(pull.get("headRefName") or "")
    return bool(re.search(rf"#{number}\b", words)) or head.endswith(f"issue-{number}")


async def live_check(
    gh: str, ref: WorkRef, rev: str, label: str, *, paused_label: str = "paused", read=_read_json
) -> Live:
    """Read the issue, its spec comment, the comments after it and its open pull requests live;
    ``NotEligible`` unless the spec the card showed still waits. A failed read refuses too."""
    comment_part, _, _digest = rev.partition("-")
    if not comment_part.isdigit():
        raise NotEligible("the card named no spec comment")
    comment_id = int(comment_part)
    repo = ref.repository
    try:
        issue = await read([gh, "api", f"repos/{repo}/issues/{ref.number}"], repo)
        comment = await read([gh, "api", f"repos/{repo}/issues/comments/{comment_id}"], repo)
        if not isinstance(issue, dict) or not isinstance(comment, dict):
            raise ValueError("unexpected shape")
        since = str(comment.get("created_at") or "")
        later = await read(
            [
                gh,
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo}/issues/{ref.number}/comments?per_page=100&since={since}",
            ],
            repo,
        )
        pulls = await read(
            [
                gh,
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--search",
                str(ref.number),
                "--json",
                "number,title,body,headRefName",
                "--limit",
                "50",
            ],
            repo,
        )
    except Exception as exc:  # noqa: BLE001 -- unread proves nothing: refuse
        log.warning("spec approval: live read of %s failed", ref.work_id, exc_info=True)
        raise NotEligible(f"the deck could not check the spec on GitHub ({exc})") from None
    names = {
        str(item.get("name") or "").casefold()
        for item in issue.get("labels") or ()
        if isinstance(item, dict)
    }
    if str(issue.get("state") or "").lower() != "open":
        raise NotEligible("its issue is closed")
    if label.casefold() not in names:
        raise NotEligible(f"its issue no longer carries the {label} label")
    if names & {paused_label.casefold(), "paused", "parked"}:
        raise NotEligible("its issue is paused or parked")
    if revision(comment_id, str(comment.get("body") or "")) != rev:
        raise NotEligible("the spec was edited since this card was drawn; read it again")
    pages = later if isinstance(later, list) else []
    rows = [row for page in pages for row in (page if isinstance(page, list) else [page])]
    if any(isinstance(row, dict) and int(row.get("id") or 0) > comment_id for row in rows):
        raise NotEligible("someone commented on the issue after the spec; read it again")
    if any(isinstance(p, dict) and _names_issue(p, ref.number) for p in pulls or ()):
        raise NotEligible("a pull request for it is open")
    return Live(str(comment.get("html_url") or ""), str(comment.get("updated_at") or ""))


def still_wanted(app: Any, message: ScheduledMessage) -> bool:
    """Whether an approval row is still to be handed to its chat: the same chat owns the Work,
    it is not paused on this deck, and its cached newest own note is the same spec. True for
    every other message; an unreadable check is not sent."""
    parsed = parse(message.id)
    if parsed is None:
        return True
    work_id, rev, _attempt = parsed
    ref = WorkRef.from_work_id(work_id)
    if ref is None:
        return False
    try:
        return (
            owner_holds(app, ref, message.chat_id)
            and cached_revision(app, ref, message.chat_id) == rev
        )
    except Exception:  # noqa: BLE001 -- unread: not sent
        log.warning("spec approval: guard for %s unread", message.id, exc_info=True)
        return False


def owner_holds(app: Any, ref: WorkRef, chat_id: str) -> bool:
    """The chat ``chat_id`` still owns the Work and the Work is not paused on this deck."""
    from .work_router import owner_of_issue

    owner = owner_of_issue(app.state.app_state, ref.repository, ref.number)
    if owner is None or owner[0] != chat_id:
        return False
    control = getattr(app.state, "control_db", None)
    # Unreadable raises: a pause the deck cannot read is not read as no pause.
    paused = control.paused_works(strict=True) if control is not None else {}
    return ref.work_id not in paused


def cached_revision(app: Any, ref: WorkRef, chat_id: str) -> str:
    """The revision of the owning chat's newest own note on the issue, when it is a spec and
    the issue's newest known comment; "" otherwise."""
    from .issue_latest_comment import newest_comment_id
    from .work_signals import SPEC_MARKER

    store = getattr(app.state, "control_db", None)
    notes = store.chat_notes(chat_id) if store is not None else []
    mine = [
        note
        for note in notes
        if note.repository == ref.repository.casefold()
        and note.number == ref.number
        and not note.is_pull
    ]
    note = max(mine, key=lambda note: note.comment_id, default=None)
    if note is None or SPEC_MARKER not in note.body:
        return ""
    if newest_comment_id(f"{ref.repository}#{ref.number}") != note.comment_id:
        return ""
    return revision(note.comment_id, note.body)


def new_row(chat_id: str, message_id: str, text: str) -> ScheduledMessage:
    now = datetime.now(UTC)
    return ScheduledMessage(id=message_id, chat_id=chat_id, text=text, due_at=now, created_at=now)
