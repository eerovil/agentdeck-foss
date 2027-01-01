"""What an open chat page is told, in one ordered stream (#6735).

There is one ``Watch`` for each chat that somebody has open. It reads and draws the chat once
and tells every ``Page`` what that page does not show yet. A page says what it shows once for
each connection, and from then on the watch knows; so nothing old can come after something new.

A pass goes from the newest line back, a ``Part`` at a time, and stops where the page already
agrees, or after a break at the oldest line that the page shows. A line is taken away only from
inside a part that was read. When a read fails the page keeps what it has and is told so, and
the pass is done again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from ...chats import Chat
from ...saving import NotRead
from .sending import Standing
from .story import Block, Part, Place, Plan, Story

log = logging.getLogger(__name__)

LOOK_S = 1.0  # how often the logs are looked at; the chat programs ring no bell
OTHERS_EVERY = 10  # looks between those at the sessions that the chat has left
RECORDS_EVERY = 5  # not every program that saves rings the bell
AGAIN_S = 2.0  # after a failed read
BEAT_S = 25.0  # base.html takes 75 seconds of silence for a dead stream
ROOM = 200  # messages waiting for a slow page, before it has to connect again
TROUBLE = "The chat could not be read just now. Trying again."


class Gone(Exception):
    """The stream is not known here: the page has to connect again."""


@dataclass
class Page:
    """One connection of one page, and what it shows."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    queue: asyncio.Queue[dict | None] = field(default_factory=lambda: asyncio.Queue(ROOM))
    shown: dict[str, str] | None = None  # prints by name, in the page's order; None: not told
    receipt: tuple[str, str, float] | None = None
    oldest: Place | None = None  # shown from here on; None: nothing shown yet
    whole: bool = True  # to be compared back to ``oldest``
    earlier: str | None = None  # the block that lines are wanted from above
    presses: dict[str, float] = field(default_factory=dict)
    told: dict[str, Any] = field(default_factory=dict)  # the last value of each plain field

    def tell(self, **news: Any) -> None:
        try:
            self.queue.put_nowait(news)
        except asyncio.QueueFull:
            # It reads too slowly. What is lost here it asks for when it connects again.
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)

    def limits(self, part: Part) -> None:
        self.tell_changed(fork_after=self.told.get("fork_after", {}) | part.fork_after)

    def tell_changed(self, **fields: Any) -> None:
        news = {key: value for key, value in fields.items() if self.told.get(key) != value}
        if news:
            self.told |= news
            self.tell(**news)


@dataclass(frozen=True)
class Sources:
    """Where a watch gets its facts. The blocking ones are called in a thread."""

    chat: Callable[[], Chat | None]
    current: Callable[[], str]  # the chat's session, when the core does not tell
    cursor: Callable[[str], Awaitable[Any]]  # changes when the session's log does
    standing: Callable[[], Standing]
    fates: Callable[[Mapping[str, float]], Mapping[str, Any]]
    panels: Callable[[str], dict] = lambda _: {}
    activity: Callable[[str], Awaitable[str]] | None = None  # what a working agent does now


class Watch:
    def __init__(self, story: Story, sources: Sources) -> None:
        self._story = story
        self._from = sources
        self._wake = asyncio.Event()
        self._reading = asyncio.Lock()  # a first page and a pass draw with the same story
        self._cursors: dict[str, Any] = {}
        self._chat: Chat | None = None
        self._plan: tuple[Plan, Any] | None = None  # with what a rollback hides
        self._proven: set[str] = set()  # sends whose line has been drawn
        self._looks = 0
        self._doing: tuple[Any, str] = None, ""  # what the agent does, and for what it was read
        self.pages: dict[str, Page] = {}

    # What the page and the bell say

    def saved(self) -> None:
        """Something was saved in the deck's records."""
        self._chat = None
        self._wake.set()

    def open(self) -> Page:
        page = Page()
        self.pages[page.id] = page
        page.tell(hello=page.id)
        return page

    def close(self, page: Page) -> None:
        self.pages.pop(page.id, None)

    def asked(
        self,
        stream: str,
        shown: Sequence[tuple[str, str]] | None,
        earlier: str | None,
        presses: Mapping[str, float],
    ) -> None:
        page = self.pages.get(stream)
        if page is None or (shown is None and page.shown is None):
            raise Gone(stream)
        if shown is not None and page.shown is None:  # said once; from then on it is told
            page.shown = dict(shown)
        page.earlier = earlier or page.earlier
        page.presses.update(presses)
        self._wake.set()

    async def first(self) -> tuple[Part, Standing | None]:
        """What a page is opened with."""
        async with self._reading:
            standing = await asyncio.to_thread(self._from.standing)
            chat = await self._read_chat()
            part = await self._story.part(chat.id, self._plan_of(chat, standing))
            self._note_proven(part.blocks)
            return part, self._without_proven(standing)

    # The work

    async def run(self) -> None:
        """Until cancelled. A pass that fails is done again; no page is dropped for it."""
        wait = 0.0
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), wait)
            self._wake.clear()
            try:
                async with self._reading:
                    good = await self._pass()
            except Exception:
                log.exception("a look at an open chat failed")
                good = self._troubled()
            wait = LOOK_S if good else AGAIN_S

    async def _read_chat(self) -> Chat:
        chat = self._chat
        if chat is None or self._looks % RECORDS_EVERY == 0:
            chat = await asyncio.to_thread(self._from.chat)
            if chat is None:
                raise NotRead("the chat is not in the records")
            self._chat = chat
        return chat

    def _plan_of(self, chat: Chat, standing: Standing | None) -> Plan:
        """The core knows at once where the chat is; what the logs tell comes later."""
        return self._story.plan(chat, (standing and standing.session) or self._from.current())

    async def _pass(self) -> bool:
        pages = [page for page in self.pages.values() if page.shown is not None]
        self._looks += 1
        try:
            started = time.time()
            # Sends before lines: one that is read by now has its line in the log by now.
            standing = await asyncio.to_thread(self._from.standing)
            chat = await self._read_chat()
            plan = self._plan_of(chat, standing)
            if (plan, chat.hidden) != self._plan:
                self._all_whole()
                self._plan = plan, chat.hidden
            changed = await self._changed(plan)
            panels = self._from.panels(plan.stretches[-1].session) if pages else {}
            if pages and self._from.activity:
                works = standing and standing.working
                now = (standing.turn, panels.get("questions")) if works else None
                new = any("activity" not in page.told for page in pages)
                if changed or new or self._doing[0] != now:
                    key = plan.stretches[-1].session
                    self._doing = now, (await self._from.activity(key) if works else "")
                panels["activity"] = self._doing[1]
            parts = _Parts(self._story, chat.id, plan)
            for page in pages:
                if page.whole or changed:
                    await self._catch_up(page, parts, plan, chat.hidden)
                    # Ordered after these lines on this connection. A hidden tab may
                    # acknowledge the latest position when it becomes visible.
                    page.receipt = uuid.uuid4().hex, plan.stretches[-1].session, started
                    page.tell(receipt=page.receipt[0])
                if page.earlier:
                    await self._load_earlier(page, parts, plan)
            for page in pages:
                await self._tell_sends(page, standing)
                page.tell_changed(trouble="", **panels)
        except NotRead as exc:
            log.warning("an open chat could not be read: %s", exc)
            return self._troubled()
        return True

    def _troubled(self) -> bool:
        """The logs' places are noted already, so the next pass compares each page whole."""
        self._all_whole()
        for page in self.pages.values():
            if page.shown is not None:
                page.tell_changed(trouble=TROUBLE, unknown=True)
        return False

    def _all_whole(self) -> None:
        for page in self.pages.values():
            page.whole = True

    async def _changed(self, plan: Plan) -> bool:
        """Whether a log has grown. The current one tells it to every page; another one makes
        each page be compared whole, since its late lines are not at the end."""
        keys = list(dict.fromkeys(stretch.session for stretch in reversed(plan.stretches)))
        changed = False
        for number, key in enumerate(keys):
            if number and self._looks % OTHERS_EVERY and key in self._cursors:
                continue
            cursor = await self._from.cursor(key)
            if self._cursors.get(key) == cursor:
                continue
            if number and key in self._cursors:
                self._all_whole()
            self._cursors[key] = cursor
            changed = True
        return changed

    async def _catch_up(
        self, page: Page, parts: _Parts, plan: Plan, hidden: Mapping[str, Any]
    ) -> None:
        assert page.shown is not None
        places = {name: plan.place(name) for name in page.shown}
        if lost := [name for name, place in places.items() if place is None]:
            _tell_part(page, (), lost, None)
            page.shown = {name: shown for name, shown in page.shown.items() if places[name]}
        known = [place for place in places.values() if place is not None]
        oldest, newest = min(known, default=None), max(known, default=None)
        stretches = {plan.stretches[number] for number, _ in known}
        legs = {item.leg for item in stretches if item.session not in hidden}
        end: Place | None = None
        following: str | None = None
        while True:
            part = await parts.before(end, legs)
            page.limits(part)
            first = part.first if oldest is None else max(part.first, oldest)
            blocks = tuple(block for block in part.blocks if block.place >= first)
            self._compare(page, plan, blocks, first, end, following)
            if not part.more or (blocks if oldest is None else part.first <= oldest):
                more = part.more or len(blocks) < len(part.blocks)
                page.tell_changed(more=more)
                break
            if not page.whole and newest is not None and part.first <= newest:
                break
            end = part.first
            following = blocks[0].name if blocks else following
        page.whole = False

    async def _load_earlier(self, page: Page, parts: _Parts, plan: Plan) -> None:
        """Asked again after a break, the same block has been answered already."""
        assert page.shown is not None
        asked = page.earlier
        assert asked is not None
        end = next((plan.place(name) for name in page.shown), None)
        if end is not None and plan.place(asked) == end:
            while True:
                part = await parts.before(end, frozenset())
                page.limits(part)
                self._compare(page, plan, part.blocks, part.first, end, asked)
                if part.blocks or not part.more:
                    break
                end = part.first
            page.tell_changed(more=part.more)
        page.earlier = None
        page.tell(earlier=asked)

    def _compare(
        self,
        page: Page,
        plan: Plan,
        blocks: Sequence[Block],
        first: Place,
        end: Place | None,
        following: str | None,
    ) -> None:
        """Tell the page what differs between ``first`` and ``end``."""
        assert page.shown is not None
        self._note_proven(blocks)
        above, inside, below = {}, {}, {}
        for name, print in page.shown.items():
            place = plan.place(name)
            where = (
                above
                if place is None or place < first
                else inside
                if end is None or place < end
                else below
            )
            where[name] = print
        now = {block.name: block for block in blocks}
        gone = [name for name in inside if name not in now]
        differ = [n for n, block in enumerate(blocks) if inside.get(block.name) != block.print]
        stay = [name for name in now if name in inside]
        if stay != [name for name in inside if name in now]:
            differ = [0, len(blocks) - 1]  # another order
        if differ or gone:
            part = blocks[differ[0] : differ[-1] + 1] if differ else ()
            next_ = blocks[differ[-1] + 1].name if differ and differ[-1] + 1 < len(blocks) else None
            fresh = {name for name, block in now.items() if inside.get(name) != block.print}
            _tell_part(page, part, gone, next_ or following, fresh)
        page.shown = above | {block.name: block.print for block in blocks} | below

    async def _tell_sends(self, page: Page, standing: Standing | None) -> None:
        if standing is not None:
            left = self._without_proven(standing)
            assert left is not None
            page.tell_changed(
                sends=[asdict(row) for row in left.rows], working=left.working, turn=left.turn
            )
        if page.presses:
            asked = dict(page.presses)
            fates = await asyncio.to_thread(self._from.fates, asked)
            page.presses = {
                id: at
                for id, at in page.presses.items()
                if id not in asked or fates.get(id, {}).get("starting")
            }
            if any(not item.get("starting") for item in fates.values()):
                page.tell(fates=dict(fates))
            else:
                page.tell_changed(fates=dict(fates))

    def _note_proven(self, blocks: Sequence[Block]) -> None:
        self._proven.update(send for block in blocks for send in block.sends)

    def _without_proven(self, standing: Standing | None) -> Standing | None:
        """Without the sends that a drawn line has proven read before the core has said so."""
        if standing is None:
            return None
        rows = tuple(row for row in standing.rows if row.id not in self._proven)
        return replace(standing, rows=rows)


def _tell_part(
    page: Page,
    blocks: Sequence[Block],
    gone: Sequence[str],
    following: str | None,
    fresh: set[str] | None = None,
) -> None:
    page.tell(
        lines=[
            {"name": block.name}
            | (
                {"print": block.print, "html": block.html, "sends": block.sends}
                if fresh is None or block.name in fresh
                else {}
            )
            for block in blocks
        ],
        gone=list(gone),
        next=following,
    )


class _Parts:
    """One pass's reads, shared by its pages."""

    def __init__(self, story: Story, chat: str, plan: Plan) -> None:
        self._story, self._chat, self._plan = story, chat, plan
        self._read: dict[Place | None, Part] = {}

    async def before(self, end: Place | None, shown: Sequence[int] | set | frozenset) -> Part:
        part = self._read.get(end)
        if part is None:
            part = await self._story.part(self._chat, self._plan, end, shown)
            self._read[end] = part
        return part


class Watches:
    """The watches of this web program. Each lives while it has a page."""

    def __init__(self, make: Callable[[str], Watch]) -> None:
        self._make = make
        self._open: dict[str, tuple[Watch, asyncio.Task]] = {}

    def of(self, chat: str) -> Watch:
        """The chat's watch, also for one look without a stream."""
        return self._open[chat][0] if chat in self._open else self._make(chat)

    def saved(self) -> None:
        for watch, _task in tuple(self._open.values()):
            watch.saved()

    async def stream(self, chat: str) -> AsyncIterator[str]:
        if chat not in self._open:
            watch = self._make(chat)
            self._open[chat] = watch, asyncio.create_task(watch.run(), name="chat-watch")
        watch, task = self._open[chat]
        page = watch.open()
        try:
            while True:
                try:
                    news = await asyncio.wait_for(page.queue.get(), BEAT_S)
                except TimeoutError:
                    news = {"beat": int(time.time())}
                if news is None:
                    return
                yield f"event: story\ndata: {json.dumps(news)}\n\n"
        finally:
            watch.close(page)
            if not watch.pages and self._open.get(chat, (None,))[0] is watch:
                del self._open[chat]
                task.cancel()

    def asked(self, chat: str, stream: str, *also: Any) -> Page:
        if chat not in self._open:
            raise Gone(stream)
        watch = self._open[chat][0]
        watch.asked(stream, *also)
        return watch.pages[stream]
