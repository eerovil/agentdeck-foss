"""The Work overview's comment-free line counts, made in the background (#4812).

A Work row shows a pull request's size without whole-line comments when a checkout on this
host counted its ``base...head`` (``code_lines.COUNTER``). Those counts live in the web
process's memory, so each overview build hands this step the open pull requests it shows. The
step reads a missing base commit once (``GitContextResolver.refresh_base``), counts the
pull requests in their Work's own checkouts, and rebuilds the overview when something landed.
One that could not be read or counted yet is tried again by its own timer, since nothing else
wakes a quiet deck.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from . import code_lines

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Wanted:
    """An open pull request a Work row shows, and where it may be counted."""

    repository: str
    number: int
    base: str | None
    head: str
    checkouts: tuple[str, ...] = ()


class RowCounts:
    # As long as a counter's unknown is kept: an earlier try would find the same unknown.
    RETRY_S = code_lines._UNKNOWN_S

    def __init__(self, counter: code_lines.LocalCounter | None = None) -> None:
        self._counter = counter or code_lines.COUNTER
        self._app: Any = None
        self._wanted: dict[tuple[str, int], Wanted] = {}
        self._task: asyncio.Task | None = None
        self._again = False
        self._timer: asyncio.TimerHandle | None = None
        # The counts this step reported, so one the counter dropped from its bounded memory
        # and made again does not rebuild the overview on every pass (#4822 helpers).
        self._reported: set[tuple[str, str, str]] = set()

    def offer(self, app: Any, wanted: Iterable[Wanted]) -> None:
        """What the newest overview build shows; counted in the background, never awaited."""
        self._app = app
        merged: dict[tuple[str, int], Wanted] = {}
        for item in wanted:
            # One pull request a pass reaches twice (a parent Work's gather too) keeps every
            # Work's checkouts (#4822 helpers).
            key = (item.repository.lower(), item.number)
            held = merged.get(key)
            if held is not None:
                item = replace(
                    item, checkouts=tuple(dict.fromkeys(held.checkouts + item.checkouts))
                )
            merged[key] = item
        self._wanted = merged
        self._start()

    def _start(self) -> None:
        if self._task is not None and not self._task.done():
            self._again = True
            return
        try:
            self._task = asyncio.get_running_loop().create_task(
                self._run_all(), name="work-row-counts"
            )
        except RuntimeError:
            return  # no loop (a synchronous caller): the next build offers it again

    async def _run_all(self) -> None:
        while True:
            self._again = False
            try:
                retry = await self._run()
            except Exception:  # noqa: BLE001 -- a count never fails the overview
                log.exception("counting the Work rows' code lines failed")
                retry = True
            if self._again:
                continue
            if self._timer is not None:
                self._timer.cancel()
            self._timer = (
                asyncio.get_running_loop().call_later(self.RETRY_S, self._start) if retry else None
            )
            return

    async def _run(self) -> bool:
        """Count what is wanted; True when something is left to try again later."""
        items = list(self._wanted.items())
        # One row that raises keeps the others' counts and still rebuilds the overview.
        results = await asyncio.gather(
            *(self._one(key, item) for key, item in items), return_exceptions=True
        )
        done = []
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                log.warning("counting a Work row's code lines failed", exc_info=result)
                result = (False, True)
            done.append(result)
        if any(landed for landed, _retry in done):
            overview = getattr(getattr(self._app, "state", None), "work_overview", None)
            if overview is not None:
                overview.refresh_soon()
        return any(retry for _landed, retry in done)

    async def _one(self, key: tuple[str, int], item: Wanted) -> tuple[bool, bool]:
        """``(landed, retry)`` for one pull request."""
        landed = False
        base = item.base
        if base is None:
            assistant = getattr(getattr(self._app, "state", None), "assistant", None)
            resolver = getattr(assistant, "context_resolver", None)
            read = getattr(resolver, "refresh_base", None)
            base = await read(item.repository, item.number) if read is not None else None
            if base is None:
                return (False, read is not None and getattr(resolver, "reads_github", False))
            # Kept, so a retry does not read it again, and the row changed: rebuild (#4812).
            if self._wanted.get(key) is item:
                self._wanted[key] = replace(item, base=base)
            landed = True
        if self._counter.held(item.repository, base, item.head) is not None:
            return (landed, False)
        counted = await self._counter.count(
            item.repository, base, item.head, candidates=item.checkouts
        )
        # Only a pull request a checkout of its repository here may hold is tried again: a
        # candidate cwd counts once its origin named the repository (``count``), so a deleted
        # or unrelated one, or another host's pull request, keeps no timer.
        maybe = self._counter.has_checkout(item.repository)
        seen = (item.repository.lower(), base.lower(), item.head.lower())
        new = counted is not None and seen not in self._reported
        if new:
            if len(self._reported) >= 4 * code_lines._CACHED:
                self._reported.clear()
            self._reported.add(seen)
        return (landed or new, counted is None and maybe)


ROW_COUNTS = RowCounts()
