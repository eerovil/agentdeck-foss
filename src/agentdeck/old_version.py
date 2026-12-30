"""The one rule for two web versions running at once (#6659).

A background job that sends or starts something must not run in both, so a new web process
starts such jobs when every web process that ran beside it at its start has exited, and it has
then taken in the last of what they saved (#6721). A new job of that kind goes in the list in
``app.lifespan``; a pass that pages need asks `may_act` first.

Only the exit counts. The supervisor's drained command names no process: after two quick
updates it may mean the middle one while the oldest still sends (#5107).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Hashable, Iterable

from .scheduled_messages import replaced_web_workers, still_running, stop_process

log = logging.getLogger(__name__)

#: How often the new process looks whether the old one has exited.
POLL_S = 1.0
#: How long it waits before it stops the old one itself: the fallback for one that hangs on
#: its way out. 135 waits of 27-29 Dec 2026 took 12 s at the median and 135 s at most.
WAIT_LIMIT_S = 600.0


class OldVersion:
    """The web processes this one replaces: those beside it when it was made. One that
    starts later is its replacement, never something to wait for."""

    def __init__(
        self,
        others: Callable[[], Iterable[Hashable]] = replaced_web_workers,
        alive: Callable[[Hashable], bool] = still_running,
        stop: Callable[[Hashable], None] = stop_process,
    ) -> None:
        self._left = set(others())
        self._alive = alive
        self._stop = stop
        self._looked = not self._left

    @property
    def gone(self) -> bool:
        """Whether every one of them has exited; once true it stays true."""
        self._left = {process for process in self._left if self._alive(process)}
        return not self._left

    @property
    def may_act(self) -> bool:
        """Whether they are gone and what they saved last is known here."""
        return self._looked and self.gone

    async def wait(self) -> None:
        """Until they have exited: one stopped at ``WAIT_LIMIT_S`` is waited for all the same."""
        loop = asyncio.get_running_loop()
        stop_at: float | None = loop.time() + WAIT_LIMIT_S
        log.info("waiting for web worker(s) %s to exit before sending", self._left)
        while not self.gone:
            if stop_at is not None and loop.time() >= stop_at:
                log.warning("web worker(s) %s still there; stopping", self._left)
                for process in self._left:
                    self._stop(process)
                stop_at = None
            await asyncio.sleep(POLL_S)
        log.info("the replaced web worker exited; sending")

    def start_jobs(
        self, starts: Iterable[Callable[[], object]], last_look: Callable[[], Awaitable[object]]
    ) -> asyncio.Task | None:
        """Call each of ``starts`` once they are gone and ``last_look``, which returns only
        when it has succeeded, is done; the task that waits, if one must."""
        if self.may_act:
            _start_all(starts)
            return None

        async def start_later() -> None:
            await self.wait()
            await last_look()
            self._looked = True
            _start_all(starts)

        return asyncio.create_task(start_later(), name="jobs-after-old-version")


def _start_all(starts: Iterable[Callable[[], object]]) -> None:
    for start in starts:
        try:
            start()
        except Exception:  # noqa: BLE001 - one job must not keep the others from starting
            log.exception("background job %r did not start", start)
