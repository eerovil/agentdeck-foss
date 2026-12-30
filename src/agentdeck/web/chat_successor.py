"""Fencing a chat's one continuation, and stepping over a fence nothing will lift.

``chat_successors`` lets a chat have exactly one successor, so two presses cannot fork
it. Nothing deletes a reservation once its start has been dispatched, so a start that
failed later — or one whose in-memory record a web restart dropped — leaves the row
behind and every later continuation of that chat is refused, forever, with no way out
(#1620).

Every path that continues a chat needs that step-over, and until #2127 only one of them
had it: the Continue button, but not the poller delivery that moves a card to another
account when the first account runs out of quota. The usage move of a Work's chat (#3362)
is the third. The rule lives here so they cannot drift apart again.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Request

from ..chat_read import continuation_note as note_text
from ..chat_read import load_lines
from ..chats import NOT_KNOWN, Chats, Claimed, Kind, Refused
from ..saving import NotMatched, NotRead, SaveError
from .deps import get_injector, get_state

log = logging.getLogger(__name__)

# How long the status strip keeps calling a dropped token provisional. A start whose
# in-memory record is gone only means "gone" once the strip itself would have given up,
# so the fence borrows that window rather than inventing a second one.
LOST_RECHECKS = 90


def blocking_start_is_live(injector: Any, token: str, reserved_at: datetime) -> bool:
    """Whether the reservation fencing this chat still has a real start behind it.

    Only a start this process can still see running, or one too young for a restart to
    have been ruled out, has earned the fence.
    """
    if reserved_at.tzinfo is None:
        reserved_at = reserved_at.replace(tzinfo=UTC)
    start = injector.started_chat(token)
    if start is None:
        grace = timedelta(seconds=LOST_RECHECKS)
        return datetime.now(UTC) - reserved_at < grace
    if start.status.state == "failed":
        return False
    # Accepted, but the provider never named a session. The status strip calls that a
    # dead end too, and no later poll changes it.
    return start.status.state != "complete"


async def reserve_chat_successor(
    request: Request, source: str, token: str, *, newest_run: tuple[str, str] | None = None
) -> str | None:
    """``reserve_successor`` for a route."""
    return await reserve_successor(
        get_state(request), lambda: get_injector(request), source, token, newest_run=newest_run
    )


async def reserve_successor(
    state: Any,
    injector: Callable[[], Any],
    source: str,
    token: str,
    *,
    newest_run: tuple[str, str] | None = None,
) -> str | None:
    """Fence this chat's one continuation, stepping over a start that has died.

    A conflict is only real while the reservation holding it has a live start behind it.
    Once that start is gone the fence is a corpse, and refusing because of it is what
    leaves a chat permanently un-continuable (#1620).

    ``source`` is reserved against exactly as given. A key that is not its chat's newest leg
    is refused, and that refusal is load-bearing for a caller holding a *frozen* leg: a
    replayed context delivery must fence the leg it originally decided about, never whichever
    leg the chat has moved on to since. A caller that means "wherever this chat is now"
    resolves that itself before calling.

    ``newest_run`` fences the reservation on that Run still being its Work's newest (#2862).
    ``injector`` is read only when a conflict has to be weighed.

    ``new`` or ``reserved``: the start may be made, once by whoever first hands it over.
    ``dispatched``: it was handed over already. ``linked``: its session is known. ``conflict``
    and ``superseded``: no. None: it was not saved.
    """
    if state.saves is None:
        return None

    def claim(chats: Chats, dead: str | None = None) -> Claimed:
        if dead is not None:
            chats.let_go(dead)
        if source not in chats.members().chat_by_session:
            chats.own_chat(source)
        also = state.budget_db.still_newest_run(*newest_run) if newest_run is not None else ()
        return chats.claim(Kind.NEXT, token, source, also=also)

    try:
        claimed = await state.saves.saved((), claim)
        start = claimed.start
        fenced = start.token != token or start.handed_over is NOT_KNOWN
        if not claimed.new and fenced and start.session is None:
            if blocking_start_is_live(injector(), start.token, start.at):
                return "conflict" if start.token != token else "reserved"
            start, _new = claimed = await state.saves.saved(
                (), lambda chats: claim(chats, start.token)
            )
    except NotMatched:
        return "superseded"
    except Refused:
        return "conflict"
    except (SaveError, NotRead, sqlite3.Error):
        log.warning("could not save that %s goes on", source, exc_info=True)
        return None
    if claimed.new:
        return "new"
    if start.token != token or start.source != source:
        return "conflict"
    if start.session is not None:
        return "linked"
    return "dispatched" if start.handed_over else "reserved"


async def continuation_note(
    state: Any,
    accounts: Iterable[Any],
    session: Any,
    *,
    provider: Any,
    config: Any,
    before: str = "",
    after: str = "",
    mid_task: bool = False,
) -> str:
    """The first message of a chat continued from ``session``, note and all (#4169).

    A transcript that cannot be read costs the quotes, never the start: the new chat can
    still read the old one, or say that it could not. So does a quote that would stop the
    message: words from the old chat can make it too long, or be ones the target provider
    silently drops (`user_message_refusal`), and only the deck's own words are safe there.
    """
    from ..providers import PROVIDERS

    try:
        lines = await load_lines(
            session.key,
            leg_keys=state.chat_session_keys(session.key),
            sessions=state.sessions,
            accounts_by_key={account.key: account for account in accounts},
            providers=PROVIDERS,
        )
    except Exception:  # noqa: BLE001 - the quotes are a help, not the point
        log.exception("continue: could not read %s for its note", session.key)
        lines = None
    issues = [f"{ref.repository}#{ref.number}" for ref in session.issues]
    title = session.display_title
    message = (
        before
        + note_text(session.key, title=title, issues=issues, lines=lines or (), mid_task=mid_task)
        + after
    )
    if config.too_long(message) or provider.user_message_refusal(message) is not None:
        message = before + note_text(session.key, issues=issues, mid_task=mid_task) + after
    return message
