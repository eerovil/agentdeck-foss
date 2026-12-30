"""One program's copies of what is saved about chats, kept equal to the records (#6721).

``SaveLine`` makes the program's own saves, one after another and never on the main loop.
``Follower`` takes in what anybody saved, this program too. Pages read the copies in
``AppState``. A save that nobody waits for changes them at once; one made in ``sure`` changes
them when it is saved. The follower leaves a chat alone until then, so that nothing jumps back.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from .chats import Chats
from .saving import NotKnown, rings

if TYPE_CHECKING:
    from .state import AppState

log = logging.getLogger(__name__)

RETRY_S = 1.0
RETRY_AT_MOST_S = 30.0
_AT_ONCE = 50  # chats in one read: about 60 ms on the live records of 29 Dec 2026


class SaveLine:
    def __init__(self, database: Path, chats: Chats | None = None) -> None:
        self.database = database
        self.chats = chats or Chats(database)
        # From here on the follower tells. Copies are to be loaded after this.
        self.place = self.chats.moved_since(2**62)[1]
        self._thread = ThreadPoolExecutor(1, thread_name_prefix="chat-saves")
        self._lock = threading.Lock()
        self._waiting: Counter[str] = Counter()
        self._unsure: set[str] = set()
        self._asked: list[tuple[tuple[str, ...], Future, Callable[[], object]]] | None = None
        self.on_unsure: Callable[[], None] = lambda: None

    def put[T](self, sessions: Iterable[str], save: Callable[[Chats], T]) -> Future[T]:
        """Save after all that is in the line already. ``sessions`` are those whose copies the
        caller changes. A save that fails or answers False makes the follower read them again."""
        sessions = tuple(sessions)

        def run() -> T:
            saved: T | bool = False
            try:
                saved = save(self.chats)
                return saved
            finally:
                with self._lock:
                    self._waiting -= Counter(sessions)
                    if saved is False:
                        self._unsure.update(sessions)
                if saved is False:  # one that saved something rings
                    self.on_unsure()

        with self._lock:
            self._waiting.update(sessions)
        return self._thread.submit(run)

    def later(
        self,
        sessions: Iterable[str],
        save: Callable[[Chats], object],
        show: Callable[[], object] = lambda: None,
    ) -> None:
        """A save that nobody waits for; a failure is logged. ``show`` changes the copies, at
        once, or in ``sure`` after the save. Without a main loop to hold up, it is saved at once."""
        sessions = tuple(sessions)
        if self._asked is not None:
            with self._lock:  # until it is shown
                self._waiting.update(sessions)
            self._asked.append((sessions, self.put(sessions, save), show))
            return
        show()
        future = self.put(sessions, save)
        future.add_done_callback(_log_failure)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            wait([future])

    async def saved[T](self, sessions: Iterable[str], save: Callable[[Chats], T]) -> T:
        """A save that the caller must know of: raises what ``Chats`` raises."""
        # Whoever stops waiting takes nothing out of the line.
        return await asyncio.shield(asyncio.wrap_future(self.put(sessions, save)))

    async def sure[T](
        self,
        change: Callable[[], T],
        read_back: Callable[[set[str]], Awaitable[object]] | None = None,
    ) -> T:
        """What ``change`` answers, once all that it saves with ``later`` is saved. Raises what
        ``Chats`` raises, and the copies are then as they were: the same call again saves again.
        After a save that may have landed, ``read_back`` makes them what is saved."""
        self._asked = asked = []
        try:
            answer = change()
        finally:
            self._asked = None
        failed: Exception | None = None
        unknown: set[str] = set()
        try:
            # All of them, also after a failure, so that none is left with nobody to log it.
            for sessions, future, show in asked:
                try:
                    await asyncio.shield(asyncio.wrap_future(future))
                    show()
                except Exception as exc:  # noqa: BLE001 -- raised below
                    failed = failed or exc
                    if isinstance(exc, NotKnown):
                        unknown.update(sessions)
        finally:
            with self._lock:
                for sessions, _future, _show in asked:
                    self._waiting -= Counter(sessions)
        if unknown and read_back is not None:
            try:
                await read_back(unknown)
            except Exception:  # noqa: BLE001 -- the follower tries until it can
                log.warning("what may have been saved could not be read back", exc_info=True)
        if failed is not None:
            raise failed
        return answer

    def waiting(self) -> set[str]:
        with self._lock:
            return set(self._waiting)

    def take_unsure(self) -> set[str]:
        with self._lock:
            unsure, self._unsure = self._unsure, set()
            return unsure

    def close(self) -> None:
        """Make what is still in the line, then close."""
        self._thread.shutdown()
        self.chats.close()


def _log_failure(future: Future) -> None:
    with suppress(CancelledError):
        if error := future.exception():
            log.warning("a save about a chat failed", exc_info=error)


class Follower:
    def __init__(
        self,
        state: AppState,
        line: SaveLine,
        heard: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._state, self._line, self._heard = state, line, heard
        self._place = line.place
        self._left: set[str] = set()  # chats still to be taken in, whatever moves
        self._unsure: set[str] = set()  # sessions of which a save did not succeed
        self._looking = asyncio.Lock()
        self._woken = asyncio.Event()

    def wake(self) -> None:
        """Look now: a program that does not ring may have saved something."""
        self._woken.set()

    async def follow(self) -> None:
        """For as long as the program runs."""
        loop = asyncio.get_running_loop()

        def unsure() -> None:
            with suppress(RuntimeError):  # the loop has ended
                loop.call_soon_threadsafe(self.wake)

        self._line.on_unsure = unsure
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._listen())
            while True:
                await self._woken.wait()
                self._woken.clear()
                await self.catch_up()

    async def _listen(self) -> None:
        while True:
            try:
                async for _ in rings(self._line.database):
                    self.wake()
            except Exception:  # noqa: BLE001 -- whoever else wakes the follower still does
                log.warning("cannot listen for saves about chats", exc_info=True)
            await asyncio.sleep(RETRY_AT_MOST_S)

    async def catch_up(self) -> None:
        """Until a look has succeeded, however long that takes."""
        pause = RETRY_S
        while True:
            try:
                await self.look()
                return
            except Exception:  # noqa: BLE001 -- the copies stay as they were
                log.warning("what is saved about chats could not be taken in", exc_info=True)
            await asyncio.sleep(pause)
            pause = min(2 * pause, RETRY_AT_MOST_S)

    async def look(self) -> None:
        """Take in all that was saved before this call."""
        async with self._looking:
            if self._heard is not None:
                await self._heard()
            chats = self._line.chats
            # What this program saved before the call is in the records after this.
            await self._line.saved((), lambda _: None)
            while True:
                if unsure := self._unsure | self._line.take_unsure():
                    self._unsure = unsure
                    self._left |= set((await asyncio.to_thread(chats.ids_of, unsure)).values())
                    self._unsure = set()
                moved, reached = await asyncio.to_thread(chats.moved_since, self._place)
                self._left |= moved
                self._place = reached
                for ids in _batches(self._left):
                    await self._take_in(ids, reached)
                if not self._left:
                    return
                # Something of these was saved while they were read.
                await self._line.saved((), lambda _: None)

    async def _take_in(self, ids: list[str], reached: int) -> None:
        chats = self._line.chats

        def read():
            found = list({chat.id: chat for chat in chats.chats(ids).values()}.values())
            return found, chats.tokens_of(s.key for chat in found for s in chat.sessions)

        found, tokens = await asyncio.to_thread(read)
        # From here to the end nothing else runs on the main loop. In this order: a save that
        # has left the line has moved its chat by then.
        waiting = self._line.waiting()
        newer, _ = chats.moved_since(reached)
        fits = [
            chat
            for chat in found
            if chat.id not in newer and not any(s.key in waiting for s in chat.sessions)
        ]
        self._state.take_in(fits, tokens)
        self._left -= set(ids) - ({chat.id for chat in found} - {chat.id for chat in fits})


def _batches(ids: set[str]) -> list[list[str]]:
    every = sorted(ids)
    return [every[at : at + _AT_ONCE] for at in range(0, len(every), _AT_ONCE)]
