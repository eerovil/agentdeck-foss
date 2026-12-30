"""What a chat is doing, asked in one place (#6721).

``ChatDoor.look`` gives the answers for one job's pass or one drawing of a page, from one list of
the chats. Each is a ``chat_state.State`` from the ``ChatTable``, which the web program runs.

An answer that is ``NOT_KNOWN`` is no reason to start, send or stop anything.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from .chat_state import State, Why, Word
from .models import Session
from .saving import NotRead, SaveError

if TYPE_CHECKING:
    from .chat_table import ChatTable
    from .chats import ChatSnapshot
    from .config import AppConfig
    from .state import AppState

log = logging.getLogger(__name__)

RETRY_S = 1.0  # after a failed read

type Doing = Callable[[Session], State]


def not_known(session: Session) -> State:
    return State(Word.NOT_KNOWN, Why.NOT_READ, session.key, confirmed=False)


def is_known(doing: State) -> bool:
    """Whether a job may start, send, drop or stop something because of this answer."""
    return doing.confirmed and doing.word is not Word.NOT_KNOWN


def reset_of(session: Session, doing: State) -> datetime | None:
    """When the limit that surely stopped this very session ends, if that is said."""
    if not is_known(doing) or doing.turn_open or doing.why is Why.SENT:
        return None
    return doing.limit_until if doing.session == session.key else None


def drawn(session: Session, doing: State) -> Session:
    """A copy for a page, its own turn and question as the chat's state has them. Work that
    others do for it is not in ``thinking``, as ever: ``told`` has it."""
    if doing.word is Word.RESTING and not doing.confirmed and doing.why is not Why.WENT_QUIET:
        doing = replace(doing, word=Word.NOT_KNOWN)  # an old picture proves no rest
    own = doing.turn_open or doing.why is Why.SENT
    own = own and doing.word is Word.WORKING
    asks = doing.word is Word.ASKS and doing.why is Why.QUESTION
    failed = doing.word in (Word.FAILED, Word.LIMITED)
    return replace(
        session,
        told=doing,
        thinking=own,
        lifecycle_active=own,
        activity=(session.activity or "Working") if own else None,
        question=doing.question or ("It asked a question." if asks else None),
        stalled=doing.why is Why.WENT_QUIET,
        turn_failed=failed,
        turn_refusal=session.turn_refusal if failed else "",
        automatic_retry_at=doing.limit_until if doing.word is Word.LIMITED else None,
        last_progress=doing.life_at or session.last_progress,
    )


class ChatDoor:
    """``table`` is there from the first ``heard`` until ``close``. In the page program of a pair
    (#6909) it is a copy, kept by its partner; while that one is silent the copy is old."""

    def __init__(self, state: AppState, config: AppConfig) -> None:
        self._state, self._config = state, config
        self._follower: asyncio.Task | None = None
        self.table: ChatTable | None = None
        state.told_for_pages, state.told_of_earlier = self.for_pages, self.of_earlier

    def look(self) -> Doing:
        return partial(self._say, self._state.chat_snapshot())

    def for_pages(self, chats: ChatSnapshot | None = None) -> Doing:
        """``look`` for a page, which is drawn also when the records cannot be read."""
        if chats is not None:
            return partial(self._say, chats)
        with suppress(NotRead):
            return self.look()
        return not_known

    def of(self, session: Session) -> State:
        """One answer for a job, which does nothing on ``NOT_KNOWN``."""
        try:
            return self.look()(session)
        except NotRead:
            log.warning("what a chat is doing cannot be told", exc_info=True)
            return not_known(session)

    def working_table(self) -> ChatTable | None:
        ended = self._follower is not None and self._follower.done()
        return self.table if self.table and self.table.ready.is_set() and not ended else None

    def _say(self, chats: ChatSnapshot | None, session: Session) -> State:
        """``chats`` is read once for a pass: a read for every session took half of a page."""
        return self._answer(session, chats)

    def of_earlier(self, session: Session, chats: ChatSnapshot | None = None) -> State:
        """Of a session whose chat went on in another one: what its own file says."""
        with suppress(NotRead):
            return self._answer(session, chats or self._state.chat_snapshot(), session.key)
        return not_known(session)

    def _answer(
        self, session: Session, chats: ChatSnapshot | None, earlier: str | None = None
    ) -> State:
        if (table := self.working_table()) is None:
            return not_known(session)
        key = self._state.chat_identity_key(session.key, chats)
        found, old_since = table.state_of(key, earlier)
        if found is None:
            return not_known(session)
        return replace(found, confirmed=False) if old_since else found

    async def _follow(self, table: ChatTable) -> None:
        try:
            await table.read_apart()
        except* OSError:
            log.warning("could not read accounts apart; reading them here", exc_info=True)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(table.follow())
            tasks.create_task(self._tell_pages(table))
            tasks.create_task(self._keep_old(table))

    async def _keep_old(self, table: ChatTable) -> None:
        """All that the deck lists is at hand, however old: read after the recent chats, so that
        those do not wait for it."""
        await table.ready.wait()
        kept = None
        with self._state.bus.subscribe("sessions") as changes:
            while True:
                if (listed := frozenset(self._state.sessions)) != kept:
                    try:
                        await table.keep(listed)
                    except (NotRead, SaveError):
                        log.warning("old chats could not be read; trying again", exc_info=True)
                        await asyncio.sleep(RETRY_S)
                        continue
                    kept = listed
                await changes.get()

    async def _tell_pages(self, table: ChatTable) -> None:
        """Whose state moved in the table, to the pages that show it. They take nothing else
        from there: a new title or message is told by who found it, and telling that here too
        drew every list twice (#6885)."""
        before, sure = {}, None
        while True:
            turned = table.turned
            now, was_sure = table.state_numbers(), sure
            sure = table.ready.is_set() and table.old_since is None
            try:
                moved = [id for id in now.keys() | before.keys() if now.get(id) != before.get(id)]
                if sure is not was_sure:
                    self._state.sessions_changed()
                elif moved:
                    legs = self._state.chat_snapshot().legs_by_chat
                    keys = {key for id in moved for key in legs.get(id, ())}
                    self._state.sessions_changed(keys)
            except NotRead:
                log.warning("pages could not be told what moved; trying again", exc_info=True)
                sure = was_sure
                await asyncio.sleep(RETRY_S)
                continue
            before = now
            await turned.wait()

    async def heard(self) -> None:
        """Before the first page: the table starts."""
        if self.table is None:
            self.table = await asyncio.to_thread(_new_table, self._config)
            self._follower = asyncio.create_task(self._follow(self.table), name="chat-table")
            self._follower.add_done_callback(self._tell_the_end)

    def _tell_the_end(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()):
            log.error("the chat table stopped following", exc_info=error)
            self._state.sessions_changed()

    async def close(self) -> None:
        table, follower = self.table, self._follower
        self.table = self._follower = None
        if table is not None and follower is not None:
            follower.cancel()
            await asyncio.gather(follower, return_exceptions=True)
            await asyncio.to_thread(table.close)


def _new_table(config: AppConfig) -> ChatTable:
    # Here, because these load the agent programs' code, which itself loads who asks the door.
    from .chat_table import NEWEST, RECENT, ChatTable
    from .core.ownership import saved_mode
    from .core.records import NEW
    from .core_says import CoreRecords
    from .reading import CLAUDE, CODEX, Reading, keep_path

    programs = {"claude_code": CLAUDE, "codex": CODEX}
    database = Path(config.history.db_path).expanduser()
    readings = {}
    for account in config.accounts:
        if program := programs.get(account.provider):
            key = f"{account.provider}:{account.label}"
            folder = Path(account.config_dir).expanduser()
            readings[key] = Reading(
                program, folder, keep_path(database, key), recent=RECENT, newest=NEWEST
            )
    # The choice only changes while this program is stopped.
    core = CoreRecords(database) if saved_mode(database) == NEW else None
    return ChatTable(database, readings, core)
