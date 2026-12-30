"""The page program's half of the pair (#6909): a copy of what the background program works out.

The copy is laid into the same ``AppState``, chat door and Works service that pages always read, so
no page knows where its lists come from. Until the first whole copy nothing is known, and the
program is not ready. When the background program is silent the copy stays, marked old: a state that
is old is not confirmed, and no job acts on one.
"""

from __future__ import annotations

import asyncio
import logging
import pickle
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI

from . import github_silence, github_suspension, pair_link, voice_lines, wayfinder_map
from .assistant import AssistantService
from .background import MAP_TOPIC, TOPICS, packed
from .chat_state import State
from .collector import Collector, _project_published
from .git_context import GitContext
from .models import Session
from .pair_link import SILENT_AFTER_S, Ended, NotLive, Peer
from .saving import NotRead
from .triage import AssistantView
from .web.work_view import WORKS_TOPIC, WorkOverview, WorkOverviewService, WorkPart
from .work import WorkRef

log = logging.getLogger(__name__)

ANSWER_S = 10.0
WORKS_ANSWER_S = 120.0  # a pass on a busy computer; a dead partner is noticed long before
WORK_ANSWER_S = 3.0  # a page waits for it, and can read for itself
CONNECT_AGAIN_S = 0.5
LOOK_AT_FACTS_S = 0.5


@dataclass
class TableCopy:
    """What ``ChatDoor`` asks of the live list of chats."""

    ready: asyncio.Event = field(default_factory=asyncio.Event)
    turned: asyncio.Event = field(default_factory=asyncio.Event)
    old_since: datetime | None = None
    #: Of each chat, and of each session that it has left.
    told: dict[str, tuple[State, Mapping[str, State]]] = field(default_factory=dict)
    addresses: Mapping[str, str] = field(default_factory=dict)
    ask: Callable[..., Awaitable[Any]] | None = None

    def state_of(self, id: str, earlier: str | None = None) -> tuple[State | None, datetime | None]:
        state, left = self.told.get(self.addresses.get(id, id), (None, {}))
        return left.get(earlier) if earlier else state, self.old_since

    def one(self, id: str) -> SimpleNamespace | None:
        """What the new chat page reads of ``ChatTable.one``."""
        state, old = self.state_of(id)
        return state and SimpleNamespace(row=SimpleNamespace(state=state), old_since=old)

    async def open(self, id: str) -> SimpleNamespace | None:
        try:
            await self.ask("open", id)
        except (NotLive, RuntimeError) as error:
            raise NotRead(str(error)) from error
        return self.one(id)

    def close(self) -> None:
        pass


class PageCopy:
    """Holds the connection for as long as the page program runs."""

    def __init__(self, app: FastAPI, socket: Path) -> None:
        self._app, self._socket = app, socket
        self._state = app.state.app_state
        self.table = TableCopy(ask=self.ask)
        self._table_old: datetime | None = None
        #: Since when the background program has said nothing; None while it is heard.
        self.silent_since: datetime | None = datetime.now(UTC)
        self._peer: Peer | None = None
        self._asked: dict[int, asyncio.Future] = {}
        self._number = 0
        self._late: set[asyncio.Task] = set()  # questions for a Work past their time
        self._facts: dict[str, bytes] = {}
        self._facts_moved = asyncio.Event()
        self._whole = False  # whether this connection has brought its whole copy
        self._had_one = False
        self._boss_turns: dict[str, str] = {}  # as the background program last told them
        self._suspended: tuple = ()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._state.bus.on_followed = self._facts_moved.set
        self._task = asyncio.create_task(self._run(), name="page-copy")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def tell_soon(self) -> None:
        self._facts_moved.set()

    def not_live_since(self) -> datetime | None:
        """For the mark on every page. Before the first copy no page is served."""
        return self.silent_since if self._had_one else None

    async def _run(self) -> None:
        while True:
            try:
                reader, writer = await asyncio.open_unix_connection(str(self._socket))
            except OSError:
                await asyncio.sleep(CONNECT_AGAIN_S)
                continue
            peer = Peer(reader, writer)
            try:
                if peer.same_user() and await pair_link.greet(peer, self._app.state.revision):
                    await self._follow(peer)
            except (Ended, OSError, TimeoutError) as error:
                log.warning("the background program's connection ended: %s", error)
            except Exception:
                log.exception("what the background program sent was not taken in; connecting again")
            finally:
                peer.close()
                self._lost()
            await asyncio.sleep(CONNECT_AGAIN_S)

    async def _follow(self, peer: Peer) -> None:
        self._peer, self._facts = peer, {}
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self._send_facts(peer))
                tasks.create_task(self._listen(peer))
        except* (Ended, OSError) as errors:
            raise Ended(str(errors.exceptions[0])) from None

    async def _listen(self, peer: Peer) -> None:
        reading = asyncio.create_task(peer.read())
        try:
            while True:
                done, _ = await asyncio.wait({reading}, timeout=SILENT_AFTER_S)
                if not done:  # it hangs or the computer is busy: the same connection may go on
                    self._mark(datetime.now(UTC))
                    continue
                kind, body = reading.result()
                if kind == "moved":
                    await self._take(body)
                    self._whole = self._had_one = True
                elif kind == "answer":
                    number, found, error = body
                    if (waiting := self._asked.pop(number, None)) and not waiting.done():
                        if error is None:
                            waiting.set_result(found)
                        else:
                            waiting.set_exception(RuntimeError(error))
                if self._whole:
                    self._mark(None)
                reading = asyncio.create_task(peer.read())
        finally:
            reading.cancel()

    def _lost(self) -> None:
        self._peer = None
        self._whole = False
        waiting, self._asked = self._asked, {}
        self._late.clear()  # the next connection is asked afresh
        for one in waiting.values():
            if not one.done():
                one.set_exception(NotLive())
        self._mark(datetime.now(UTC))

    def _mark(self, since: datetime | None) -> None:
        if since is not None and self.silent_since is not None:
            return  # silent already: since the first time
        moved, self.silent_since = self.silent_since != since, since
        self.table.old_since = since or self._table_old
        if moved and self._had_one:
            if since:
                log.warning("the background program is silent; pages are marked")
            self._state.deployment_changed()
            self._state.sessions_changed()  # every state is confirmed again, or not any more

    # Taking in

    async def _take(self, body: dict[str, Any]) -> None:
        accounts = {account.key: account for account in self._app.state.accounts}
        collector = self._app.state.collector

        def unpack():
            sessions = {key: pickle.loads(item) for key, item in body["sessions"].items()}
            files: dict[str, list[tuple[Session, Path]]] = {}
            for key, file in body["files"].items():
                one = sessions[key]
                files.setdefault(one.account_key, []).append((one, Path(file)))
            for key, some in files.items():
                if account := accounts.get(key):
                    collector._provider(account).learn_files(account, some)
            return (
                sessions,
                {id: pickle.loads(item) for id, item in body["told"].items()},
                {name: pickle.loads(item) for name, item in body["fields"].items()},
                {key: pickle.loads(item) for key, item in body["labels"].items()},
            )

        sessions, told, fields, labels = await asyncio.to_thread(unpack)
        state, table, whole = self._state, self.table, body["whole"]
        # From here to the end nothing else runs on the main loop.
        by_account: dict[str, list] = {}
        for session in sessions.values():
            by_account.setdefault(session.account_key, []).append(session)
        for key, some in by_account.items():
            if account := accounts.get(key):
                # The runtime's controls as they are now, not as when the chat was packed.
                _project_published(collector._provider(account), account, some)
        chats = state.chat_snapshot()
        state.sessions.update(
            # Without the issues laid on it there, as a scan gives it: they go into its name.
            (key, state.with_saved(replace(session, issues=()), chats))
            for key, session in sessions.items()
        )
        gone = [key for key in state.sessions if key not in sessions] if whole else body["gone"]
        for key in gone:
            state.sessions.pop(key, None)
        if whole:
            table.told = {}
        table.told.update(told)
        for id in body["untold"]:
            table.told.pop(id, None)
        table.addresses = fields.pop("addresses", table.addresses)
        if "table" in fields:
            there, self._table_old = fields.pop("table")
            table.old_since = self.silent_since or self._table_old
            table.ready.set() if there else table.ready.clear()
        self._app.state.assistant.take(
            fields.pop("cards", None), labels, None if whole else body["unlabelled"]
        )
        if "silences" in fields:
            github_silence.show(fields.pop("silences"))
            state.deployment_changed()
        if "suspended" in fields:
            before, self._suspended = self._suspended, fields.pop("suspended")
            github_suspension.take(self._suspended, before)
        self._take_boss_turns(fields.pop("boss_turns", self._boss_turns))
        for name, value in fields.items():
            setattr(state, name, value)
        if whole:
            collector.copied()
        moved = body["moved"]
        if whole or moved is None:
            state.sessions_changed()
        elif moved:
            state.sessions_changed(moved)
        # What was announced while nobody listened is not known: with a whole copy, all of it.
        for topic, data in [*body["topics"], *((one, None) for one in TOPICS if whole)]:
            if topic == "scheduled":
                self._app.state.scheduled_messages.note_stored()
            elif topic == MAP_TOPIC:
                wayfinder_map.bump_generation()
                state.bus.publish(WORKS_TOPIC)
            else:
                state.bus.publish(topic, data)

    def _take_boss_turns(self, turns: dict[str, str]) -> None:
        """A message the scans saw ends a mute, unless it is one that was sent from here."""
        before, self._boss_turns = self._boss_turns, turns
        if not self._had_one:  # no page was served yet, so nothing is muted
            self._state.boss_turn_digests = turns | self._state.boss_turn_digests
            return
        for key, digest in turns.items():
            if before.get(key) != digest:  # else an older one than what was sent from here
                self._state.boss_turn_seen(key, digest)

    # Telling and asking

    def _facts_now(self) -> dict[str, object]:
        state = self._state
        return {
            "opened": dict(state.live_window.opened_at),
            "mute_leases": state.mute_leases,
            "followed": state.bus.followed("chat:"),
            "talks": tuple(sorted(voice_lines.voice_on)),
            "usage": state.usage,
            "usage_credential_errors": state.usage_credential_errors,
            "mac_waiting": state.mac_waiting,
            "session_sent_at": state.session_sent_at,
            "open_pages": state.open_pages,
        }

    async def _tell(self, peer: Peer) -> None:
        moved = {}
        for name, value in self._facts_now().items():
            if self._facts.get(name) != (item := packed(value)):
                self._facts[name] = item
                moved[name] = value
        if moved:
            await peer.send("facts", moved)

    async def _send_facts(self, peer: Peer) -> None:
        while True:
            self._facts_moved.clear()
            await self._tell(peer)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._facts_moved.wait(), LOOK_AT_FACTS_S)

    async def ask(self, what: str, *args: Any, wait: float | None = None) -> Any:
        """The answer, or ``NotLive``. Asked once; never again by itself."""
        if (peer := self._peer) is None or self.silent_since is not None:
            raise NotLive()
        self._number += 1
        number = self._number
        self._asked[number] = answer = asyncio.get_running_loop().create_future()
        try:
            await self._tell(peer)  # what it is asked about goes by what is known here
            await peer.send("ask", (number, what, args))
            return await asyncio.wait_for(answer, wait or ANSWER_S)
        except (OSError, TimeoutError) as error:
            raise NotLive() from error
        finally:
            self._asked.pop(number, None)

    async def work_part(self, ref: WorkRef, **how: Any) -> WorkPart | None:
        """``read_work_part`` in the background program, or ``NotLive`` after ``WORK_ANSWER_S``,
        a send that is held up included. While a question that took longer is still open no other
        is asked, so a page does not wait again on a partner that hangs."""
        if self._late:
            raise NotLive()
        # Never cancelled: a fact already noted as sent would then be lost.
        asking = asyncio.create_task(self.ask("work", ref, how))
        asking.add_done_callback(self._no_longer_late)
        done, _ = await asyncio.wait({asking}, timeout=WORK_ANSWER_S)
        if done:
            return asking.result()
        self._late.add(asking)
        raise NotLive()

    def _no_longer_late(self, asking: asyncio.Task) -> None:
        self._late.discard(asking)
        if not asking.cancelled():
            asking.exception()  # whoever asked has gone on without it


class CopiedAssistant(AssistantService):
    """The cards and the pull request labels from the background program (#6911). Which mutes
    end is decided here, as ever."""

    def bind(self, copy: PageCopy) -> None:
        self._copy = copy
        self._ending: asyncio.Task | None = None

    async def start(self) -> None:
        self._ending = asyncio.create_task(self._end_mutes(), name="mute-ends")

    async def stop(self) -> None:
        if self._ending is not None:
            self._ending.cancel()
            await asyncio.gather(self._ending, return_exceptions=True)
        await super().stop()

    async def _end_mutes(self) -> None:
        """Also while the background program is away."""
        while True:
            await asyncio.sleep(LOOK_AT_FACTS_S)
            if not self.state.mute_leases:
                continue
            self.state.expire_mute_leases()
            sessions = self.state.sessions
            self._unmute_blocked_targets(
                [
                    card
                    for card in self.view.insights
                    if (session := sessions.get(card.session_key))
                    # Answered a moment ago: the card is older than the answer.
                    and not self.state.session_awaiting_reply(session)
                ]
            )

    def take(
        self,
        view: AssistantView | None,
        labels: Mapping[str, GitContext],
        gone: Iterable[str] | None,
    ) -> None:
        """``gone``: the chats without labels now; None when ``labels`` are all there are."""
        if view is not None:
            self.view = view
        if gone is None:
            self._contexts.show(labels)
        elif labels or gone:
            left = {key: one for key, one in self.contexts.items() if key not in gone}
            self._contexts.show(left | labels)

    def request_refresh(self) -> bool:
        """The delivery that asks for it is a fact of this program."""
        self._copy.tell_soon()
        return True

    async def ensure_session_context(self, session: Session) -> GitContext | None:
        held = self._contexts.get(session.key)
        if held is None or not self._context_is_current(session, held):
            # What it brings wakes the chat's page. Without it the held labels stay, and the
            # next look asks.
            with suppress(NotLive, RuntimeError):
                await self._copy.ask("context", session.key)
        return self._contexts.get(session.key)


class CopiedCollector(Collector):
    """The accounts, and what needs no scan: the computer's load, the queue, the usage and the
    agents' runtime, which pages also send answers through. Scans are asked for."""

    scans = False

    def bind(self, copy: PageCopy) -> None:
        self._copy = copy
        self.state.chats_copied = True

    def copied(self) -> None:
        keys = {account.key for account in self.accounts}
        self._initial_scan_attempts |= keys
        self._initial_scan_successes |= keys
        self._initial_scans_done.set()

    async def load_sessions(self, account_key: str, session_ids: frozenset[str]) -> bool:
        return await self._copy.ask("load", account_key, frozenset(session_ids))

    async def scan_now(self, account_key: str) -> bool:
        try:
            return await self._copy.ask("scan", account_key)
        except NotLive:
            return False


class CopiedWorks(WorkOverviewService):
    """The Works list from the background program. When it is built, and all that a new list
    sends (a push, a wake, a ping), is decided here as ever."""

    _has_last = False

    async def _build(self, *, now: datetime, changed_since: datetime | None) -> WorkOverview:
        # "Nothing new" is an answer only to a page program that has the last list.
        again, self._has_last = not self._has_last, False
        found = await self._app.state.page_copy.ask(
            "works", changed_since, again, wait=WORKS_ANSWER_S
        )
        if found is None:
            self._has_last = True
            return self.overview
        overview, let_go, points, dates = await asyncio.to_thread(pickle.loads, found)
        self._app.state.let_go_works = let_go
        if points is not None:
            self._app.state.work_status_points = points
        if dates is not None:
            self._app.state.work_dates_read = (dates, now)
        self._has_last = True
        return overview
