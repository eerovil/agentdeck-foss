"""Keep the declared repositories' issue and pull request lists warm (#1115).

The front page's board strip reads the shared GitHub cache and deliberately
never refreshes it: a page render must not spend GitHub quota. Something else
has to fill that cache. It used to fall out of a background agent's own sweep,
which meant switching that agent off left nothing refreshing the lists at all:
they went days old, every card filed since read as a closed issue, and a whole
Poller Instance vanished from the strip.

So the refresh belongs here instead: to the deck, not to a feature that may be
turned off. It is one ``gh issue list`` and one ``gh pr list`` per declared
repository per cycle, through the same shared, rate-limited, cross-process cache
every other reader goes through, so a second process refreshing at the same
moment costs one lease rather than a second call.

The same rounds do three small duties beside the lists (#6840), each on its own so that one
failing never stops another: read again open pull requests nothing has told of for an hour,
at most ``QUIET_PULLS_MAX`` a round, so 48 reads an hour; delete old answers once a day; and
check that a listed change also brought a notice (``github_silence``).

Web-process owned and restart-safe by construction: what it holds only spaces its own reads,
and the cache it fills is a file every process shares.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from pathlib import Path

from . import github_silence

log = logging.getLogger(__name__)


class IssueRefreshService:
    """Refresh the shared issue/pull cache on a timer."""

    QUIET_S = 3600.0
    CLEAN_EVERY_S = 24 * 3600.0

    def __init__(
        self,
        issues,
        *,
        interval_s: float,
        enabled: bool = True,
        notices: Path | None = None,
        on_pulls: Callable[[], None] = lambda: None,
        on_silence: Callable[[], None] = lambda: None,
    ) -> None:
        self._issues = issues
        # Where GitHub's notices are stored; None when this deck takes none.
        self._notices = notices
        self._on_pulls = on_pulls
        self._on_silence = on_silence
        self._asked: dict[str, float] = {}  # quiet pull request -> when it was last tried
        self._cleaned_at = float("-inf")
        self._interval_s = float(interval_s)
        # A non-positive interval is the operator turning the loop off, not a
        # busy loop to guess a default for.
        self._enabled = bool(enabled) and self._interval_s > 0
        self._task: asyncio.Task | None = None

    @property
    def enabled(self) -> bool:
        return self._enabled

    def start(self) -> None:
        if not self._enabled or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="issue-list-refresh")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self) -> None:
        # Refresh once at startup before the first sleep. A web restart is
        # exactly when the operator is most likely to be looking at the front
        # page, and an interval-first loop would show them the old cache for a
        # full cycle.
        while True:
            await self.refresh_once()
            for duty in (self.read_quiet_pulls, self.check_silence, self.clean_up):
                try:
                    await duty()
                except Exception:  # noqa: BLE001 -- one failed duty must not stop the others
                    log.exception("GitHub upkeep failed: %s", duty.__name__)
            await asyncio.sleep(self._interval_s)

    async def refresh_once(self) -> None:
        """One pass, with its own failure swallowed.

        The cache treats a failed fetch as "keep the old value and back the key
        off", so a GitHub outage costs freshness rather than the loop.
        """
        try:
            await self._issues.resolve()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- one failed refresh must not kill the loop
            log.exception("Issue list refresh failed")

    async def read_quiet_pulls(self) -> None:
        now = time.monotonic()
        self._asked = {key: at for key, at in self._asked.items() if now - at < self.QUIET_S}
        asked = await self._issues.refresh_quiet_pulls(older_than_s=self.QUIET_S, skip=self._asked)
        self._asked.update(dict.fromkeys(asked, now))
        if asked:
            self._on_pulls()

    async def check_silence(self) -> None:
        if self._notices is None:
            return
        changes = await asyncio.to_thread(self._issues.list_changes)
        if await asyncio.to_thread(github_silence.check_all, changes, self._notices):
            self._on_silence()

    async def clean_up(self) -> None:
        now = time.monotonic()
        if now - self._cleaned_at < self.CLEAN_EVERY_S:
            return
        self._cleaned_at = now
        if gone := await asyncio.to_thread(self._issues.clean_up):
            log.info("deleted %d old answers from GitHub", gone)
