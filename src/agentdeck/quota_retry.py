"""Durable continuation of deck-owned chats after a quota reset or a lost connection."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from .chat_door import Doing, reset_of
from .chat_state import State
from .models import Session
from .saving import NotRead
from .scheduled_messages import QUOTA_RETRY_PREFIX, ScheduledMessage

log = logging.getLogger(__name__)

RETRY_TEXT = (
    "Your previous turn failed before it finished: this account had reached its usage limit, "
    "or this host lost its connection to the model or its sign-in. AgentDeck waited for the "
    "limit to reset or the connection to return; continue from the latest user message now."
)
QUOTA_RETRY_ID_PREFIX = "quota-retry:"


def message_id_for(session: Session, doing: State) -> str | None:
    """Stable id of this session's retryable quota boundary, if it has one."""
    reset = reset_of(session, doing)
    if reset is None:
        return None
    reset = reset.astimezone(UTC)
    identity = hashlib.sha256(f"{session.key}\n{reset.isoformat()}".encode()).hexdigest()[:24]
    return f"{QUOTA_RETRY_ID_PREFIX}{identity}"


def message_for(
    session: Session, doing: State, *, now: datetime | None = None
) -> ScheduledMessage | None:
    """One stable scheduled continuation for a retryable quota failure."""
    reset = reset_of(session, doing)
    message_id = message_id_for(session, doing)
    if message_id is None or reset is None:
        return None
    reset = reset.astimezone(UTC)
    return ScheduledMessage(
        id=message_id,
        chat_id=session.chat_id or session.key,
        text=RETRY_TEXT,
        due_at=reset,
        created_at=(now or datetime.now(UTC)),
        hold_reason=f"{QUOTA_RETRY_PREFIX}{session.key}:{reset.timestamp()}",
    )


class QuotaRetryService:
    """Observe normalized sessions and schedule each provider-declared retry once."""

    def __init__(
        self,
        sessions: Callable[[], Iterable[Session]],
        current_key: Callable[[str], str],
        schedule: Callable[[ScheduledMessage], ScheduledMessage | None],
        exists: Callable[[str], bool] = lambda _message_id: False,
        *,
        look: Callable[[], Doing],
        bus=None,
    ) -> None:
        self._look = look
        self._sessions = sessions
        self._current_key = current_key
        self._schedule = schedule
        self._exists = exists
        self._bus = bus
        self._task: asyncio.Task | None = None

    def reconcile(self, *, now: datetime | None = None) -> int:
        """Persist newly observed retries; return how many rows were accepted."""
        added = 0
        doing = self._look()
        for session in self._sessions():
            # First: almost no chat has a retry, and finding a chat's current session is the
            # slow part of this pass over every chat (#6753).
            message = message_for(session, doing(session), now=now)
            if (
                message is not None
                and self._current_key(session.key) == session.key
                and not self._exists(message.id)
                and self._schedule(message) is not None
            ):
                added += 1
        return added

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="quota-retries")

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
                    log.warning("no quota retry was planned", exc_info=True)
                if sessions is None:
                    return
                await sessions.get()
                while sessions.get_nowait() is not None:
                    pass
        finally:
            if sessions is not None:
                sessions.close()
