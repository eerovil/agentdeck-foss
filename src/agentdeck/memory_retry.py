"""Wake a Work's chat that its memory cap stopped, and tell it why (#5204).

Every owned Claude worker runs in a systemd scope with its own memory cap (#1546). When the
cap kills it, the scope ends with ``Result=oom-kill`` and the runtime records the worker's
exit reason as ``memory_cap``; a plain ``kill -9`` leaves no failed scope, so nothing else
reads as memory. Until now that reason only changed the chat's wording, and the Work waited
for a person.

This planner runs in the web process, beside the quota retry (``quota_retry.py``), and works
the same way: on every chat change it looks at the chats that own a Work (not an older leg of
it, nor a chat a poller Run holds, nor a Work a person finished since) and are stopped with
that reason, and stores one scheduled message per death, due ``DELAY`` later. A death older
than ``MAX_AGE`` is left alone, so the first pass after a deploy wakes nothing a person
already left; its age is read from when the runtime saw it die, as a long turn is last fed
hours before. The message says the chat was stopped for using too much memory and asks it to
run its heavy work lighter.

- The row id names the Work and the death (the chat's key and its turn stamp), so planning
  the same death again, from another web worker or after a restart, is the same row.
- At most ``PER_HOUR`` wakes are planned per Work in a rolling hour, counted by the Work's
  part of the id, so a new leg or a new owner chat of the same Work shares the count. With
  the hour's wakes used, the death is stored as a cancelled row, never sent and never
  planned again, and the Work reads Needs you with the reason.
- Just before sending, ``still_wanted`` reads the whole check again: the chat is still the
  Work's own and stopped by the same death (a person who wrote to it meanwhile started the
  worker again, which clears the reason), and fewer than ``PER_HOUR`` of the Work's wakes
  went out in the hour before, by when they went, as a runtime away can hold a planned
  one. Otherwise the wake is cancelled, for good.
- A wake a restart left mid-send replays only to the leg it was planned for, whose delivery
  fence knows whether it already got it.

The owner chose this web-only form over a runtime-owned one (#5204): a person's message that
lands in the moment between that check and the send can still be followed by the wake, and a
row stored but never sent still counts towards the hour.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta

from .chat_door import Doing
from .chat_state import Word
from .models import Session, SessionStatus
from .providers.session_roles import WORK_ROLES
from .saving import NotRead
from .scheduled_messages import MEMORY_WAKE_SOURCE_PREFIX, ScheduledMessage
from .worker_limits import EXIT_MEMORY_CAP

log = logging.getLogger(__name__)

MEMORY_RETRY_ID_PREFIX = "memory-retry:"
# Assumed (#5204): long enough for the host to settle, short enough that nobody notices.
DELAY = timedelta(seconds=90)
# Chosen by the owner as a per-hour rate; the number is assumed (#5204).
PER_HOUR = 3
WINDOW = timedelta(hours=1)
# A dead turn's date is when it was last fed, up to a long turn before its death.
MAX_AGE = timedelta(hours=2)
REFUSED_REASON = f"memory wake limit: {PER_HOUR} an hour"


def wake_text() -> str:
    """What the woken chat is told. The cap is not named: an account may set its own."""
    return (
        "AgentDeck stopped your previous turn because this chat used more memory than a chat "
        "may: the kernel killed its worker, and everything it was running, background "
        "shells and their programs included, died with it. Nothing you did since is lost from "
        "the transcript, but the commands that were running did not finish. Continue from "
        "where you got to, and run the heavy work in a lighter way so it fits: one heavy run "
        "at a time instead of several at once, queued as an `agentdeck job` where that "
        "applies, or on smaller inputs."
    )


def stopped_by_memory(session: Session | None) -> bool:
    """Whether this chat's worker was stopped by its memory cap and nothing runs it now."""
    return bool(
        session is not None
        and getattr(session, "worker_exit_reason", "") == EXIT_MEMORY_CAP
        and getattr(session, "status", None) is not SessionStatus.LIVE
        and not getattr(session, "thinking", False)
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def death_stamp(session: Session) -> datetime | None:
    """When the dead turn was last fed, else the chat's last message: the death's date."""
    return getattr(session, "turn_cut_off_at", None) or getattr(session, "last_message_at", None)


def death_at(session: Session) -> datetime | None:
    """When the cap killed it, as the runtime saw it, else the death's date above: an older
    runtime does not say, and a long turn is last fed hours before it dies."""
    return getattr(session, "worker_exit_at", None) or death_stamp(session)


def death_id(session: Session) -> str:
    """A stable name for this chat's memory death, read the same by every pass; "" when the
    chat carries no date to tell one death from the next, and then it is never woken."""
    stamp = death_stamp(session)
    if stamp is None:
        return ""
    return _digest(f"{session.key}\n{stamp.astimezone(UTC).isoformat()}")


def work_prefix(work_id: str) -> str:
    """The id prefix every memory wake of this Work carries, whatever its chat."""
    return f"{MEMORY_RETRY_ID_PREFIX}{_digest(work_id)}:"


def message_id_for(session: Session, work_id: str) -> str:
    return f"{work_prefix(work_id)}{death_id(session)}"


def wake_id(
    session: Session, current_key: Callable[[str], str], work_of: Callable[[Session], str | None]
) -> str:
    """The id of the wake this chat's death calls for, "" for none: a chat its memory cap
    stopped, the current leg of a Work's own chat (``work_of`` says which Work, None for an
    older leg's, a Run's, a finished or not its owner's), with a dated death. Read both when
    the wake is planned and again just before it is sent."""
    if not stopped_by_memory(session) or session.owned_role not in WORK_ROLES:
        return ""
    if current_key(session.key) != session.key or not death_id(session):
        return ""
    work_id = work_of(session)
    return message_id_for(session, work_id) if work_id else ""


def wake_pending(session: Session | None, pending_ids: Iterable[str]) -> bool:
    """Whether a memory wake of this chat's current death waits to be sent."""
    if not stopped_by_memory(session) or not death_id(session):
        return False
    suffix = ":" + death_id(session)
    return any(i.startswith(MEMORY_RETRY_ID_PREFIX) and i.endswith(suffix) for i in pending_ids)


def wake_wanted(
    message: ScheduledMessage,
    session: Session,
    *,
    current_key: Callable[[str], str],
    work_of: Callable[[Session], str | None],
    sent_since: Callable[[str, datetime], list[str]],
    now: datetime | None = None,
) -> bool:
    """Whether an unsent memory wake still goes, read just before it is sent: the chat it
    reaches is still the Work's own, stopped by the same death (the whole id matches), and
    fewer than ``PER_HOUR`` of the Work's wakes went out in the hour before now, whenever
    they were planned. True for every other message."""
    if not message.id.startswith(MEMORY_RETRY_ID_PREFIX):
        return True
    if wake_id(session, current_key, work_of) != message.id:
        return False
    prefix = message.id.rpartition(":")[0] + ":"
    since = (now or datetime.now(UTC)) - WINDOW
    return sum(1 for i in sent_since(prefix, since) if i != message.id) < PER_HOUR


class MemoryRetryService:
    """Plan one wake per memory death of a Work's chat, ``PER_HOUR`` at most per Work."""

    def __init__(
        self,
        sessions: Callable[[], Iterable[Session]],
        current_key: Callable[[str], str],
        work_of: Callable[[Session], str | None],
        schedule: Callable[[ScheduledMessage], ScheduledMessage | None],
        exists: Callable[[str], bool],
        planned_since: Callable[[str, datetime], list[str]],
        *,
        look: Callable[[], Doing],
        bus=None,
    ) -> None:
        self._look = look
        self._sessions = sessions
        self._current_key = current_key
        self._work_of = work_of
        self._schedule = schedule
        self._exists = exists
        self._planned_since = planned_since
        self._bus = bus
        self._task: asyncio.Task | None = None

    def reconcile(self, *, now: datetime | None = None) -> int:
        """Store the wakes newly due; return how many rows were stored."""
        now = now or datetime.now(UTC)
        added = 0
        doing = self._look()
        for session in self._sessions():
            if not stopped_by_memory(session) or doing(session).word is Word.NOT_KNOWN:
                continue
            stamp = death_at(session)
            if stamp is None or now - stamp > MAX_AGE:
                # A death this old was left for a person, or happened before this deck
                # woke anything: the first pass after a deploy must not wake it.
                continue
            message_id = wake_id(session, self._current_key, self._work_of)
            if not message_id or self._exists(message_id):
                continue
            prefix = message_id.rpartition(":")[0] + ":"
            refused = len(self._planned_since(prefix, now - WINDOW)) >= PER_HOUR
            message = ScheduledMessage(
                id=message_id,
                chat_id=session.chat_id or session.key,
                text=wake_text(),
                due_at=now + DELAY,
                created_at=now,
                # A refused death is stored as never sent, so it stays refused: once the
                # hour's wakes age out, a later pass must not wake a chat hours after it
                # stopped. A cancelled row is not counted towards the hour.
                state="cancelled" if refused else "scheduled",
                reason=REFUSED_REASON if refused else None,
                # The leg it is for: a row a restart left mid-send never goes to another.
                hold_reason=f"{MEMORY_WAKE_SOURCE_PREFIX}{session.key}",
            )
            if self._schedule(message) is not None and not refused:
                added += 1
        return added

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="memory-retries")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        sessions = self._bus.subscribe("sessions") if self._bus is not None else None
        try:
            while True:
                try:
                    self.reconcile()
                except NotRead:  # which state counts: the next change tries again
                    log.warning("no memory wake was planned", exc_info=True)
                if sessions is None:
                    return
                await sessions.get()
                while sessions.get_nowait() is not None:
                    pass
        finally:
            if sessions is not None:
                sessions.close()
