"""Move a Work's chat to another account when its usage limit stops it (#3362).

The reset retry (#3305) waits for the full account to come back. A Work's agent need not:
the deck already lists the accounts its project's Works may run on, so when the limit stops a
turn and the reset is far off, the chat continues on the next listed account with room,
the way the chat page's Continue in new chat does. The new leg joins the same chat, so
the Work, its pull requests and its wake-ons follow it, and the reset retry is cancelled
on its own once the chat's working leg has moved.

A Work whose account was picked by hand in New work (#4181) is never moved: it waits for
that account's reset. A model and effort picked there were for the Work's first chat: the new
leg starts on the new account's defaults (#5718), and a Work with such a pick moves only to
another Claude account.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .chat_door import Doing, reset_of
from .chat_state import State
from .models import Account, Session
from .pair_link import NotLive
from .providers.session_roles import WORK_ROLES
from .quota_retry import message_id_for
from .saving import NotRead

log = logging.getLogger(__name__)

#: A reset nearer than this is waited for: the new chat starts cold and reads the old one
#: again, which costs more than a short wait.
MIN_WAIT = timedelta(minutes=30)
#: How long a move that proved it started nothing waits before it is tried again.
RETRY_AFTER = timedelta(minutes=1)

#: The planner found something to start.
TOPIC = "usage_moves"

#: What one attempt came to: a chat started, nothing started (try again), or unknown.
STARTED, RETRY, SPENT = "started", "retry", "spent"


@dataclass(frozen=True)
class Move:
    """One chat the limit stopped, the account it continues on, and why, in one line."""

    session: Session
    account: Account
    token: str
    message: str
    repository: str = ""


def move_token(session: Session, doing: State) -> str | None:
    """The one session token this limit stop's move may use, or None.

    Keyed like the reset retry (session key and reset time), so a restart reaches the same
    reservation and never starts a second chat.
    """
    retry_id = message_id_for(session, doing)
    if retry_id is None:
        return None
    return hashlib.sha256(f"usage-move\n{retry_id}".encode()).hexdigest()[:32]


def pick_account(
    candidates: Iterable[Account],
    current: str,
    usage_cache: Path | None,
    planned_resets: Mapping[str, datetime] | None = None,
) -> Account | None:
    """The listed account to move to, or None when none of the others has room now."""
    from .delivery_scheduling import choose_account
    from .poller_engine import github as usage

    others = {account.key: account for account in candidates if account.key != current}
    if not others:
        return None
    notes: list[str] = []
    chosen = choose_account(
        list(others), usage_cache, notes, cold=True, planned_resets=planned_resets
    )
    for note in notes:
        log.info("usage move: %s", note)
    # ``choose_account`` still names the account that clears first when all refuse; a move
    # there would only stop again, so the reset retry is the better wait.
    if not chosen or usage.account_refusal_detail(usage_cache, chosen)[0]:
        return None
    return others[chosen]


def move_reason(source: str, reset: datetime, target: Account) -> str:
    """Why the chat moved: the line that opens the new leg's first message."""
    label = source.partition(":")[2] or source
    clock = reset.astimezone().strftime("%H:%M")
    return (
        f"The previous account ({label}) reached its usage limit until {clock}. "
        f"AgentDeck moved this Work's chat to {target.key}."
    )


class MovePlanner:
    """Goes through the chats and says which a usage limit stopped, and where each may go on.

    It starts and saves nothing. In a pair (#6911) it runs in the background program, which
    ``watch`` makes ring; the page program asks for the plan and starts what it says."""

    def __init__(
        self,
        sessions: Callable[[], Iterable[Session]],
        current_key: Callable[[str], str],
        work_repository: Callable[[Session], str | None],
        accounts_for: Callable[[str], list[Account]],
        usage_cache: Callable[[], Path | None],
        db: Any,
        *,
        look: Callable[[], Doing],
        start_choice: Callable[[Session], Any] = lambda session: None,
    ) -> None:
        self._sessions = sessions
        self._look = look
        self._current_key = current_key
        self._work_repository = work_repository
        self._accounts_for = accounts_for
        self._usage_cache = usage_cache
        self._db = db
        self._start_choice = start_choice
        self._refused: set[str] = set()  # limit stops that wait for their reset

    def plan(self, now: datetime, but: Collection[str] = frozenset()) -> list[Move]:
        """Every chat that can move now, without the tokens in ``but``."""
        doing = self._look()
        found = (self._decide(one, doing(one), now, but) for one in tuple(self._sessions()))
        return [move for move in found if move is not None]

    def still(self, move: Move) -> bool:
        """Whether that one chat is, as known here now, where the plan saw it."""
        key = move.session.key
        session = next((one for one in self._sessions() if one.key == key), None)
        return (
            session is not None
            and self._current_key(key) == key
            and move_token(session, self._look()(session)) == move.token
        )

    async def watch(self, bus: Any) -> None:
        """Ring ``TOPIC`` for each limit stop that can move, once: who starts it asks again."""
        rung: set[str] = set()
        with bus.subscribe("sessions") as sessions:
            while True:
                try:
                    if new := {move.token for move in self.plan(datetime.now(UTC), rung)}:
                        rung |= new
                        bus.publish(TOPIC)
                except Exception:  # noqa: BLE001 - one bad pass must not end the watch
                    log.exception("usage move: a look failed")
                await sessions.get()
                while sessions.get_nowait() is not None:
                    pass

    def _decide(
        self, session: Session, doing: State, now: datetime, but: Collection[str]
    ) -> Move | None:
        reset = reset_of(session, doing)
        token = move_token(session, doing)
        if token is None or reset is None or token in self._refused or token in but:
            return None
        if session.owned_role not in WORK_ROLES or session.cwd is None or not session.cwd.is_dir():
            return None
        if self._current_key(session.key) != session.key:
            return None
        if reset - now < MIN_WAIT:
            return None
        repository = self._work_repository(session)
        if repository is None:
            return None
        try:
            choice = self._start_choice(session)
        except Exception:  # noqa: BLE001 - unread is not "no pick": the next pass asks again
            log.exception("usage move: could not read what was picked for %s", session.key)
            return None
        if choice is not None and choice.account_key:
            self._refused.add(token)
            log.info(
                "usage move: %s waits for its reset at %s: its account was picked in New work",
                session.key,
                reset.isoformat(),
            )
            return None
        candidates = self._accounts_for(repository)
        if not candidates:
            return None
        # The pick does not go along (#5718), but it named a Claude model or effort, so the
        # Work is not handed to another provider with nobody there to agree.
        if choice and (choice.model or choice.effort):
            candidates = [a for a in candidates if a.provider_id == "claude_code"]
        account = pick_account(
            candidates, session.account_key, self._usage_cache(), self._db.planned_resets()
        )
        if account is None:
            # Said once per limit stop; the next stop asks again.
            self._refused.add(token)
            log.info(
                "usage move: %s waits for its reset at %s: no other listed account has room",
                session.key,
                reset.isoformat(),
            )
            return None
        return Move(
            session,
            account,
            token,
            move_reason(session.account_key, reset, account),
            repository=repository,
        )


class UsageMoveService:
    """Start each planned move at most once."""

    def __init__(
        self,
        plan: Callable[[datetime, frozenset[str]], Awaitable[list[Move]]],
        still: Callable[[Move], bool],
        db: Any,
        start: Callable[[Move], Awaitable[str]],
        *,
        bus=None,
        topic: str = "sessions",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._plan = plan
        self._still = still
        self._db = db
        self._start = start
        self._bus, self._topic = bus, topic
        self._clock = clock
        # When the last pass decided: a retry due by then has had its chance.
        self._last_pass: datetime | None = None
        self._task: asyncio.Task | None = None
        self._skipped: set[str] = set()
        self._retry_after: dict[str, datetime] = {}

    async def reconcile(self, *, now: datetime | None = None) -> int:
        """Move every newly stopped Work chat that can move; return how many started."""
        now = now or self._clock()
        self._last_pass = now
        moves = []
        early = {token for token, at in self._retry_after.items() if now < at}
        for move in await self._plan(now, frozenset(self._skipped | early)):
            if not self._still(move):
                self._retry_after[move.token] = now + RETRY_AFTER
                continue
            # At most once. A ``reserved`` row is an attempt that never reached the provider
            # (it is marked only at the start itself), so it is safe to resume; one handed over
            # may have started and is never repeated. An unreadable store decides nothing, so
            # the next pass asks again.
            try:
                start = self._db.chats.start(move.token)
            except NotRead:
                continue
            self._skipped.add(move.token)
            if start is None or start.handed_over is False:
                moves.append(move)
        outcomes = await asyncio.gather(*(self._attempt(move) for move in moves))
        return outcomes.count(STARTED)

    async def _attempt(self, move: Move) -> str:
        try:
            outcome = await self._start(move)
        except Exception:  # noqa: BLE001 - the start may have begun; never repeat it
            log.exception("usage move: %s did not report its start", move.session.key)
            return SPENT
        if outcome == STARTED:
            log.info(
                "usage move: %s stopped on its usage limit; continued on %s",
                move.session.key,
                move.account.key,
            )
        elif outcome == RETRY:
            # Nothing started, so the same limit stop may still move, a little later.
            self._skipped.discard(move.token)
            # Timed from the refusal itself: a slow one must not leave a deadline already past.
            self._retry_after[move.token] = self._clock() + RETRY_AFTER
        return outcome

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="usage-moves")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _until_retry(self) -> float | None:
        """Seconds until the earliest pending retry (0 when one is overdue), or None.

        A retry due by the last pass's decision had its chance there (or its chat has moved
        on), so it is dropped rather than woken for again. One that fell due while that pass
        was still waiting on a start has not, so it is kept and woken for at once.
        """
        tried = self._last_pass
        self._retry_after = {
            token: at
            for token, at in self._retry_after.items()
            if token not in self._skipped and (tried is None or at > tried)
        }
        due = self._retry_after.values()
        return max((min(due) - self._clock()).total_seconds(), 0.0) if due else None

    async def _run(self) -> None:
        sessions = self._bus.subscribe(self._topic) if self._bus is not None else None
        try:
            while True:
                unanswered = None
                try:
                    await self.reconcile()
                except NotLive:  # nothing was asked to change, so it may be asked again
                    unanswered = RETRY_AFTER.total_seconds()
                except Exception:  # noqa: BLE001 - one bad pass must not end the watch
                    log.exception("usage move: a pass failed")
                if sessions is None:
                    return
                # A move that started nothing is due again at its own time, whether or not
                # any chat changes before then.
                try:
                    await asyncio.wait_for(
                        sessions.get(), timeout=unanswered or self._until_retry()
                    )
                except TimeoutError:
                    continue
                while sessions.get_nowait() is not None:
                    pass
        finally:
            if sessions is not None:
                sessions.close()


async def start_moved_leg(app: Any, move: Move) -> str:
    """Start ``move``'s new leg as the next leg of the same chat.

    ``STARTED`` once the provider started it (or may have), ``RETRY`` when it is proven that
    nothing started and both fences are free again, ``SPENT`` when the outcome is unknown.
    """
    from .providers import PROVIDERS
    from .web.account_settings import saved_chat_defaults
    from .web.chat_successor import continuation_note, reserve_successor

    state = app.state.app_state
    injector = app.state.injector
    db = app.state.db
    session, account = move.session, move.account
    provider = PROVIDERS[account.provider_id]
    source = state.chat_newest_leg_key(session.key)
    reservation = await reserve_successor(state, lambda: injector, source, move.token)
    if reservation not in ("new", "reserved"):
        log.warning("usage move: %s could not reserve its next leg: %s", session.key, reservation)
        return RETRY

    async def nothing_started(why: str | None) -> str:
        await state.let_go_start(move.token)
        log.warning("usage move: %s was refused on %s: %s", session.key, account.key, why)
        return RETRY

    # The account's saved new-chat defaults, as a Continue with nothing picked uses. What New
    # work picked, or the project's model (#4723), was for the Work's first chat (#5718).
    defaults = saved_chat_defaults(db, account)
    # The limit stopped this chat in the middle of a task, so the note says to read how it
    # ended in full.
    message = await continuation_note(
        state,
        app.state.accounts,
        session,
        provider=provider,
        config=injector.config,
        before=f"{move.message}\n\n",
        mid_task=True,
    )
    if move.repository:
        from .chat_start import work_accounts

        eligible = work_accounts(app, move.repository)
        if not any(candidate.key == account.key for candidate in eligible):
            return await nothing_started("the project no longer permits this account")
    result = await injector.start_new(
        account,
        provider,
        Path(session.cwd),
        message,
        model=defaults.model,
        effort=defaults.effort,
        session_token=move.token,
        allow_over_budget=True,
        origin="continue",
        source_session_key=session.key,
        role="work",
    )
    if not result.accepted:
        return await nothing_started(result.reason)
    # The queued spawn answers later; a clean refusal there (``at_capacity``) started nothing
    # either, as Work start reads it (#2984). An unknown answer may have launched.
    answer = await injector.new_start_answer(account.key)
    if answer is not None and not answer.accepted and not answer.session_id:
        return await nothing_started(answer.reason)
    return STARTED
