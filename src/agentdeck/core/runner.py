"""The runner: the one program that hands messages to agents and watches what becomes of them.

One lane per chat takes the chat's oldest message. A message is given to the connection only
after its row says *handing over* on the disk, so a crash leaves a row that says what may have
happened, and ``_settle`` finds out before anything newer goes. A message goes back to waiting
only when it is proven that it was never written.

A turn that nothing runs any more is a reason to wake its chat (``waking``). It is saved in the
same step as the chat's own record, so a crash leaves both or neither.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from ..chats import CoreChats
from ..config import config_path, load_config
from ..error_reporting import initialize_error_reporting, install_redaction_filter
from ..local_bin import ensure_local_bin_on_path, raise_open_file_limit
from ..note_text import with_notes
from ..providers.codex.appserver import BUSY
from ..restart_nudge import RestartNudgeRegistry
from ..saving import ANY_NUMBER, NotKnown, Saver, Statement, Step, rings
from . import answering, asking, moves, records, starting, waking
from .codex_chats import CodexChats
from .connect import ClaudeChats, claude_hosts, codex_hosts, scope_ledger
from .ownership import AgentsLock, ready
from .reading import LogReader, holds_words, what_became
from .records import (
    CANCELLED,
    HANDING_OVER,
    MESSAGE,
    NOT_KNOWN,
    NOT_SENT,
    READ,
    TAKEN,
    WAITING,
    WAKE_UP,
    Chat,
    Send,
)
from .rules import Rules

log = logging.getLogger(__name__)

RULES_WITHIN_S = 2.0
ALIVE_EVERY_S = 60.0
COLLECT_IDLE_EVERY_S = 300.0
CLEAN_EVERY_S = 3600.0
JOIN_AGAIN_FIRST_S, JOIN_AGAIN_MOST_S = 1.0, 60.0
# A message that has to wait is tried after the agents did something, and this often anyway.
TRY_AGAIN_EVERY_S, TRY_AGAIN_APART_S = 20.0, 1.0
READ_AFTER_ALL = "The first one was read after all."
COMPUTER_STOPPED = "The computer stopped before the agent was seen to read it."
NOTHING_TO_TELL = "There was nothing left to tell the chat."
# Refusals that pass by themselves.
FOR_NOW = {"at_capacity", BUSY}

type Host = ClaudeChats | CodexChats


def this_boot() -> str:
    """The computer's own name for the time since it was started. Raises when it does not say:
    a guess could call a message surely unsent that was sent."""
    if sys.platform == "darwin":
        asked = ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]
        name = subprocess.run(asked, capture_output=True, text=True, check=True).stdout.strip()
    else:
        name = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if not name:
        raise RuntimeError("the computer does not say which start this is")
    return name


class Runner:
    def __init__(
        self,
        database: Path,
        connections: Mapping[str, Callable[[], Host]],
        *,
        rules: Rules | None = None,
        boot: str | None = None,
        link: Callable[[Runner], Awaitable[None]] | None = None,
        nudges: RestartNudgeRegistry | None = None,
    ) -> None:
        self.database = database
        self.saver = Saver(database, records.FORMS)
        self.boot = boot or this_boot()
        self._connections = connections
        self._rules = rules
        self._nudges = nudges
        self.hosts: dict[str, Host] = {}
        self.no_stops = asking.NoStops()
        self._link = link
        self._chat_of: dict[tuple[str, str], str] = {}
        self._views: dict[str, str] = {}
        self._lanes: dict[str, asyncio.Task[None]] = {}
        self._look_again: set[str] = set()
        # Chats whose next message has to wait for something.
        self._held_up: set[str] = set()
        # What each chat had waiting at the last look, and the chats where that has changed since
        # their lane last looked. A refused try writes, and so rings, itself.
        self._waiting: dict[str, set[int]] = {}
        self._changed: set[str] = set()
        self._try_now = asyncio.Event()
        self._cuts_saved: set[tuple[str, str]] = set()
        # Chats with a message whose reading is still to be proven, and their open logs.
        self._unread: set[str] = set()
        self._logs: dict[str, dict[Path, LogReader]] = {}
        self._happened: set[tuple[str, str | None]] = set()
        self._something_happened = asyncio.Event()

    async def _save(self, step: Step) -> tuple[int, ...]:
        return await asyncio.to_thread(self.saver.save, step)

    async def _moved(self, step: Step) -> bool:
        return await asyncio.to_thread(records.moved, self.saver, step)

    # --- its life ----------------------------------------------------------

    async def run(self) -> None:
        """Until cancelled. The agents' own programs live on; the next runner joins them."""
        try:
            await self._save(Step((Statement("DELETE FROM core_joined WHERE 1", (), ANY_NUMBER),)))
            await self._take_requests()
            async with asyncio.TaskGroup() as tasks:
                for account in self._connections:
                    tasks.create_task(self._keep_joining(account))
                tasks.create_task(self._follow())
                tasks.create_task(self._stay_alive())
                tasks.create_task(self._listen())
                tasks.create_task(self._try_again())
                if self._link is not None:
                    tasks.create_task(self._link(self))
        finally:
            for lane in self._lanes.values():
                lane.cancel()
            await asyncio.gather(*self._lanes.values(), return_exceptions=True)
            with contextlib.suppress(Exception):
                await self._say_orderly()
            for host in self.hosts.values():
                await host.stop()
            with contextlib.suppress(Exception):
                await self._save(
                    Step((Statement("DELETE FROM core_joined WHERE 1", (), ANY_NUMBER),))
                )

    async def _say_orderly(self) -> None:
        """The turns that end with this process are cut by an update, and not by a crash."""
        cut = tuple(
            Statement(
                "UPDATE core_chats SET orderly_stop = 1 WHERE account = ? AND worker_key = ?",
                (account, key),
                ANY_NUMBER,
            )
            for account, host in self.hosts.items()
            for key in host.cut_by_a_restart()
        )
        if cut:
            await self._save(Step(cut))

    async def _take_requests(self) -> None:
        """Chats that asked to be woken after a restart. Saved first and then taken off the
        list, so that a crash in between tells them once all the same."""
        if self._nudges is None:
            return
        try:
            for entry in await asyncio.to_thread(self._nudges.entries):
                rows = await asyncio.to_thread(
                    self.saver.read,
                    "SELECT id FROM core_chats WHERE account || ':' || session = ?",
                    (entry.session_key,),
                )
                if rows and not entry.is_stale(time.time(), self._nudges.ttl_s):
                    at = entry.registered_at
                    asked = waking.noticed(rows[0][0], waking.ASKED, str(at), at, {})
                    await self._save(Step(asked, durable=True))
                else:
                    log.info("nobody to wake for %s: unknown or too old", entry.session_key)
                await asyncio.to_thread(self._nudges.discard, entry)
        except Exception:
            log.exception("could not read which chats asked to be woken")

    async def _keep_joining(self, account: str) -> None:
        wait = JOIN_AGAIN_FIRST_S
        while not await self._join(account):
            await asyncio.sleep(wait)
            wait = min(wait * 2, JOIN_AGAIN_MOST_S)

    async def _join(self, account: str) -> bool:
        """Take over one account's running agents. One that fails does not stop the others: its
        chats stay *not known* and their messages wait."""
        host: Host | None = None
        try:
            host = self._connections[account]()
            host.on_state_change = lambda key: self._note(account, key)
            await host.reattach()
            await host.settle_turns(await asyncio.to_thread(self._were_working, account))
            await self._write_chats(account, host)
            await self._say_alive({account: host})
        except BaseException as exc:
            if host is not None:
                with contextlib.suppress(Exception):
                    await host.stop()
            if not isinstance(exc, Exception):
                raise
            log.exception("could not join the agents of %s; it is tried again", account)
            return False
        self.hosts[account] = host
        self._note(account, None)
        return True

    def _were_working(self, account: str) -> dict[str, float]:
        """The chats that may have worked when the last runner ended, and since when."""
        working = dict(
            self.saver.read(
                "SELECT worker_key, coalesce(working_since, (SELECT min(changed_at)"
                " FROM core_sends s WHERE s.chat = c.id AND attempt > 0 AND state <> 'not sent'"
                " AND changed_at > coalesce(last_end_at, 0))) AS since FROM core_chats c"
                " WHERE account = ? AND worker_key IS NOT NULL AND since IS NOT NULL",
                (account,),
            )
        )

        # Codex may omit a thread created just before a crash from thread/list.
        # Let the connection verify its rollout origin before adopting it.
        if account.startswith("codex:"):
            starts = records.sends(
                self.saver, "kind = 'start' AND state = 'handing over' AND session IS NOT NULL"
            )
            for start in starts:
                if start.session and start.asked["account"] == account:
                    working[start.session] = start.changed_at
        return working

    async def _listen(self) -> None:
        cleaned = 0.0
        async for _ in rings(self.database):
            try:
                await self._look()
                if time.time() - cleaned > CLEAN_EVERY_S:
                    cleaned = time.time()
                    await self._save(records.clean(cleaned))
                    await asyncio.to_thread(records.clean_files, self.database, cleaned)
            except Exception:
                log.exception("could not look for messages; the next ring tries again")

    async def _stay_alive(self) -> None:
        collected = time.monotonic()
        while True:
            await asyncio.sleep(ALIVE_EVERY_S)
            try:
                await self._say_alive(self.hosts)
            except Exception:
                log.exception("could not say that the runner is alive")
            collect = time.monotonic() - collected >= COLLECT_IDLE_EVERY_S
            if collect:
                collected = time.monotonic()
            for account, host in tuple(self.hosts.items()):
                self._note(account, None)  # should a report of a change have been lost
                try:
                    if collect:
                        await host.collect_idle()
                except Exception:
                    log.exception("could not close the resting programs of %s", account)

    async def _say_alive(self, hosts: Mapping[str, Host]) -> None:
        now = time.time()
        await self._save(
            Step(
                tuple(
                    Statement(
                        # Not a new row: a sign of life does not say that the account is back.
                        "INSERT INTO core_joined (account, alive_at, would_cut) VALUES (?, ?, ?)"
                        " ON CONFLICT (account) DO UPDATE SET alive_at = excluded.alive_at,"
                        " would_cut = excluded.would_cut",
                        (name, now, len(host.cut_by_a_restart())),
                        1,
                    )
                    for name, host in hosts.items()
                    if host.connected
                )
            )
        )

    # --- messages ----------------------------------------------------------

    async def _look(self) -> None:
        """Start a lane for every chat with a message to hand over or to settle."""
        await asyncio.to_thread(records.settle_overdue, self.saver)
        rows = await asyncio.to_thread(
            records.sends,
            self.saver,
            "state IN ('waiting', 'handing over', 'taken')"
            " OR (state = 'not known' AND provider_id IS NOT NULL) ORDER BY number",
        )
        present = await self._present_chats({row.chat for row in rows})
        waiting: dict[str, set[int]] = {}
        for row in rows:
            chat_id = present[row.chat]
            if row.state in (WAITING, HANDING_OVER):
                waiting.setdefault(chat_id, set()).add(row.number)
            else:
                self._unread.add(chat_id)
        before, self._waiting = self._waiting, waiting
        for chat_id, numbers in waiting.items():
            if numbers != before.get(chat_id):
                self._changed.add(chat_id)
            elif chat_id in self._held_up:
                continue  # tried and refused: ``_try_again`` has it
            self._start_lane(chat_id)
        for chat_id in self._unread.copy():
            await self._check_read(chat_id)

    def _start_lane(self, chat_id: str) -> None:
        if chat_id in self._lanes:
            self._look_again.add(chat_id)
        else:
            self._lanes[chat_id] = asyncio.create_task(self._lane(chat_id))

    async def _try_again(self) -> None:
        """Go on with the messages that had to wait."""
        while True:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(TRY_AGAIN_EVERY_S):
                    await self._try_now.wait()
            self._try_now.clear()
            if self._lanes:  # a try under way may be refused for what is over by now
                self._try_now.set()
            for chat_id in self._held_up.copy():
                self._start_lane(chat_id)
            await asyncio.sleep(TRY_AGAIN_APART_S)

    async def _present_chats(self, chat_ids: set[str]) -> dict[str, str]:
        """The chat that each id means today: a joined chat's messages go to the one it
        joined."""
        return await asyncio.to_thread(CoreChats(self.saver).present, chat_ids)

    async def _next(self, chat_id: str) -> Send | None:
        """What was being handed over is settled first, and a wake-up lets messages pass."""
        rows = await asyncio.to_thread(
            records.sends,
            self.saver,
            # A wake-up lets everything pass, and an answer never waits behind messages.
            "state IN ('waiting', 'handing over') ORDER BY state = 'waiting',"
            " kind != 'answer', kind = 'wake-up', number",
        )
        present = await self._present_chats({row.chat for row in rows})
        return next((row for row in rows if present[row.chat] == chat_id), None)

    async def _lane(self, chat_id: str) -> None:
        """One chat's messages, one at a time and the oldest first."""
        try:
            while True:
                self._look_again.discard(chat_id)
                self._changed.discard(chat_id)
                self._held_up.discard(chat_id)
                while (send := await self._next(chat_id)) is not None:
                    if not await self._advance(send, chat_id):
                        self._held_up.add(chat_id)
                        break
                # One that was refused goes on early only for something new, not for its own ring.
                again = self._changed if chat_id in self._held_up else self._look_again
                if chat_id not in again:
                    return
        except Exception:
            log.exception("the lane of chat %s stopped; the next look starts it again", chat_id)
        finally:
            del self._lanes[chat_id]
            self._look_again.discard(chat_id)

    async def _advance(self, send: Send, chat_id: str) -> bool:
        """Bring the chat's oldest message on. False: it has to wait, and those behind it."""
        if send.format > records.FORMAT:
            return False  # a newer runner's
        if send.kind == records.START:
            step = starting.settle if send.state == HANDING_OVER else starting.hand_over
            return await step(self, send, chat_id)
        if send.state == HANDING_OVER:
            if send.kind == records.ANSWER:
                return await answering.settle(self, send)
            return await self._settle(send, chat_id)
        chat = await asyncio.to_thread(records.chat_by_id, self.saver, chat_id)
        if chat is None or chat.session is None or chat.worker_key is None:
            return await self._not_sent(send, "The deck does not run this chat any more.")
        host = self.hosts.get(chat.account)
        if host is None or not host.connected:
            return False
        if chat.worker_key in host.set_aside:
            return await self._not_sent(send, records.SET_ASIDE)
        # Starting the chat hides an earlier cut, so that is saved first.
        if host.is_ending(chat.worker_key):
            return False
        cut = host.cut_of(chat.worker_key)
        if cut is not None and (chat_id, cut[0]) not in self._cuts_saved:
            await self._write_chats(chat.account, host, {chat.worker_key})
        if send.kind == records.ANSWER:
            return await answering.hand_over(self, send, chat, host)
        if send.again_of is not None:
            if not await self._check_read(chat_id):
                return False  # it may have been read after all, and the log cannot tell now
            if await self._first_was_read(send):
                await self._moved(Step((records.move(send, CANCELLED, READ_AFTER_ALL),)))
                return True
        # A repeat of one that told nothing yet gets its words now too.
        if send.kind == WAKE_UP and (send.again_of is None or send.text == waking.WAITING_WORDS):
            return await self._wake(send, chat, host)
        if send.sender == "deck" and not host.has_place(chat.worker_key, spare=False):
            return False
        return await self._hand_over(send, chat, host)

    async def _wake(self, send: Send, chat: Chat, host: Host) -> bool:
        """The last look before a chat is woken: is there still something to tell, may the chat
        be told now, and what exactly."""
        reasons = await asyncio.to_thread(waking.open_reasons, self.saver, chat.id)
        if chat.stopped_by_person or not reasons:
            over = [records.move(send, CANCELLED, waking.STOPPED if reasons else NOTHING_TO_TELL)]
            if chat.stopped_by_person:
                over += [*waking.dropped(reasons, waking.STOPPED), waking.give_up_unread(chat.id)]
            await self._moved(Step(tuple(over)))
            return True
        key = chat.worker_key or ""
        now = host.snapshot_of([key]).get(key) or {}
        if now.get("effective_activity") or now.get("pending_interaction"):
            return False  # it is told when it rests
        spare = all(reason.kind == waking.BACKGROUND for reason in reasons)
        if not host.has_place(key, spare=spare):
            return False
        cuts = [reason for reason in reasons if reason.kind == waking.CUT]
        cut_at = max((cut.noticed_at for cut in cuts), default=0.0)
        late = bool(cuts) and max(chat.last_end_at or 0, now.get("last_result_at") or 0) > cut_at
        quoted, lost, unsure = [], [], []
        if cuts:
            log_read = await self._check_read(chat.id)
            for row in await asyncio.to_thread(
                records.sends,
                self.saver,
                "chat = ? AND kind = ? AND carried_by IS NULL AND attempt > 0"
                " AND ((state = ? AND changed_at <= ?)"
                " OR (state = ? AND created_at <= ? AND changed_at >= ?)) ORDER BY number",
                (chat.id, MESSAGE, TAKEN, cut_at, NOT_KNOWN, cut_at, cuts[0].at),
            ):
                why = await asyncio.to_thread(self._why_not_quoted, row, log_read)
                if why is None:
                    quoted.append(row)
                    continue
                if why != waking.REPEATED:
                    lost.append(row)
                if row.state == TAKEN:
                    unsure.append(records.move(row, NOT_KNOWN, why))
        words = waking.words(reasons, quoted, len(lost), late=late)
        return await self._hand_over(
            send,
            replace(chat, stopped_by_person=0),
            host,
            words=words,
            also=[*unsure, *waking.carried(send, reasons, quoted, lost)],
            spare=spare,
        )

    def _why_not_quoted(self, row: Send, log_read: bool) -> str | None:
        """None: it surely was not read, so the wake-up may say it once more."""
        if records.sends(
            self.saver, "again_of = ? AND state NOT IN ('cancelled', 'not sent')", (row.id,)
        ):
            return waking.REPEATED
        if row.state != TAKEN:
            return row.reason
        if row.boot != self.boot:
            return COMPUTER_STOPPED  # its log may have lost its last lines
        if not log_read or row.text is None or row.files or row.text.startswith("/"):
            return waking.NOT_QUOTED
        try:
            if row.file and holds_words(Path(row.file), row.place or 0, row.text):
                return waking.FOUND
        except OSError:
            return waking.NOT_QUOTED
        return None

    async def _first_was_read(self, send: Send) -> bool:
        """Whether one that this repeats, or that one repeats, is proven to be read."""
        first = send.again_of
        while first is not None:
            earlier = await asyncio.to_thread(records.send_by_id, self.saver, first)
            if earlier is None:
                return False
            if earlier.state == READ:
                return True
            first = earlier.again_of
        return False

    async def goes_on(self, chat: Chat) -> list[Statement]:
        """The chat is given something. From here on a crash may cut a turn, so it counts as
        working, and a person's stop holds no longer."""
        works = Statement(
            "UPDATE core_chats SET working_since = coalesce(working_since, ?),"
            " stopped_by_person = 0 WHERE id = ?",
            (time.time(), chat.id),
            1,
        )
        self._views.pop(chat.id, None)
        return [works, *await self.stop_is_over(chat)]

    async def stop_is_over(self, chat: Chat) -> list[Statement]:
        """What a chat was not told because a person had stopped it is never told."""
        if not chat.stopped_by_person:
            return []
        reasons = await asyncio.to_thread(waking.open_reasons, self.saver, chat.id)
        return waking.dropped(reasons, waking.STOPPED)

    async def _hand_over(
        self,
        send: Send,
        chat: Chat,
        host: Host,
        *,
        words: str | None = None,
        also: Sequence[Statement] = (),
        spare: bool = False,
    ) -> bool:
        """``words``: a wake-up's, and ``also`` is saved with the claim."""
        text = words or send.text
        assert chat.session is not None and chat.worker_key is not None and text is not None
        path = await asyncio.to_thread(host.log_of, chat.session)
        whole = with_notes(send.notes, text)
        # A command to Claude itself must stay the first thing in the message. The connection to
        # Codex tells its chats the rules by itself.
        if not text.lstrip().startswith("/") and chat.account.startswith("claude_code:"):
            whole = await self._ask_rules(send, chat, path, whole) + whole
        given = records.provider_id(send.id)
        images, files = send.paths
        if not all(Path(name).is_file() for name in (*images, *files)):
            await self._rules_refused(send)
            return await self._not_sent(send, "A file of this message is gone.")
        if time.time() >= send.deadline_at:
            await self._rules_refused(send)
            await asyncio.to_thread(records.settle_overdue, self.saver)
            return True
        claim = records.move(
            send,
            HANDING_OVER,
            attempt=send.attempt + 1,
            session=chat.session,
            provider_id=given,
            boot=self.boot,
            file=str(path) if path else None,
            place=path.stat().st_size if path else 0,
            text=text,
            fingerprint=records.fingerprint(send.chat, text) if words else send.fingerprint,
        )
        also = [*await self.goes_on(chat), *also]
        try:
            claimed = await self._moved(Step((claim, *also), durable=True))
        except NotKnown:
            now = await asyncio.to_thread(records.send_by_id, self.saver, send.id)
            claimed = now is not None and now.attempt == send.attempt + 1
        if not claimed:  # cancelled meanwhile, or a message it was to quote is read
            await self._rules_refused(send)
            return True
        reason = ""
        try:
            async with self.no_stops.giving():
                result = await host.deliver(
                    chat.worker_key,
                    whole,
                    images=images,
                    delivery_id=given,
                    message_uuid=given,
                    delegated=chat.role == "delegated",
                    role=chat.role,  # type: ignore[arg-type]
                    automated=send.sender == "deck",
                    spare_running=spare,
                )
            reason = result.reason or ""
        except asyncio.CancelledError:
            # The runner is stopped. What was surely not written goes with the next one.
            if what_became(host, chat.worker_key, given) == WAITING:
                claimed_one = replace(send, state=HANDING_OVER, attempt=send.attempt + 1)
                await self._moved(Step(self._back_to_waiting(claimed_one), durable=True))
            raise
        except Exception as exc:
            # What became of it is read from the connection's records, not from this.
            log.exception("handing over %s failed", send.id)
            reason = f"{type(exc).__name__}: {exc}"
        found = what_became(host, chat.worker_key, given)
        # Saved before the message's own state: whoever waits for that then sees the chat at work.
        self._views.pop(chat.id, None)
        await self._write_chats(chat.account, host, {chat.worker_key})
        host.forget(given)
        send = await self._reread(send)
        if send.state != HANDING_OVER:
            return True  # the log proved it read before the connection answered
        if found == TAKEN:
            await self._moved(Step((records.move(send, TAKEN),), durable=True))
        elif found == WAITING and reason in FOR_NOW:
            await self._moved(Step(self._back_to_waiting(send), durable=True))
            await self._rules_refused(send)
            return False
        elif found == WAITING:
            return await self._not_sent(send, reason or "The chat did not take the message.")
        else:
            why = "The contact to the chat broke while the message was being written."
            await self._moved(Step(_not_known(send, why), durable=True))
        self._unread.add(chat.id)
        await self._check_read(chat.id)
        return True

    def all_hosts(self) -> dict[tuple[str, str], ClaudeChats]:
        """Every Claude account's connection. Raises when one is missing: its chats' programs
        would look like nobody's."""
        if self.hosts.keys() != self._connections.keys():
            raise RuntimeError("an account's agents are not joined yet")
        return {
            (host.account.provider_id, host.account.label): host
            for host in self.hosts.values()
            if isinstance(host, ClaudeChats)
        }

    def linked(self, chat_id: str, account: str, key: str) -> None:
        """The chat works through this program now: what its earlier one says is not the chat's."""
        for other in [at for at, chat in self._chat_of.items() if chat == chat_id]:
            del self._chat_of[other]
        self._chat_of[account, key] = chat_id
        self._views.pop(chat_id, None)

    def _back_to_waiting(self, send: Send) -> tuple[Statement, ...]:
        if send.kind == WAKE_UP and send.again_of is None:
            return waking.let_go(send)
        return (records.move(send, WAITING),)

    async def _reread(self, send: Send) -> Send:
        now = await asyncio.to_thread(records.send_by_id, self.saver, send.id)
        assert now is not None
        return now

    async def _ask_rules(self, send: Send, chat: Chat, log_file: Path | None, words: str) -> str:
        if self._rules is None:
            return ""
        try:
            async with asyncio.timeout(RULES_WITHIN_S):
                ask = self._rules.ask
                return await asyncio.to_thread(ask, send.id, chat, log_file, words)
        except Exception:
            log.warning("no rules for %s; it goes without", send.id, exc_info=True)
            return ""

    async def _rules_refused(self, send: Send) -> None:
        if self._rules is None:
            return
        try:
            async with asyncio.timeout(RULES_WITHIN_S):
                await asyncio.to_thread(self._rules.refused, send.id)
        except Exception:
            log.warning("could not tell that %s was not written", send.id, exc_info=True)

    async def _not_sent(self, send: Send, reason: str) -> bool:
        """It surely was not written. What the same sender put behind it does not go either: it
        may lean on this one."""
        behind = Statement(
            "UPDATE core_sends SET state = ?, reason = ?, changed_at = ?"
            " WHERE chat = ? AND sender = ? AND number > ? AND state = 'waiting' AND format <= ?",
            (
                NOT_SENT,
                "An earlier message of the same sender was not sent.",
                time.time(),
                send.chat,
                send.sender,
                send.number,
                records.FORMAT,
            ),
            ANY_NUMBER,
        )
        gone = (records.move(send, NOT_SENT, reason), waking.quoted_not_known(send), behind)
        if await self._moved(Step(gone, durable=True)):
            await self._rules_refused(send)
        return True

    async def _settle(self, send: Send, chat_id: str) -> bool:
        """Find out what became of a message that an earlier runner was handing over."""
        chat = await asyncio.to_thread(records.chat_by_id, self.saver, chat_id)
        host = self.hosts.get(chat.account) if chat else None
        if chat is None or chat.worker_key is None:
            to, reason = NOT_KNOWN, "The deck does not run this chat any more."
        elif host is None:
            return False
        else:
            self._unread.add(chat_id)
            log_read = await self._check_read(chat_id)
            send = await self._reread(send)
            if send.state != HANDING_OVER:
                return True
            if send.boot != self.boot:
                to, reason = NOT_KNOWN, "The computer stopped while it was being handed over."
            elif not log_read or chat.worker_key in host.set_aside:
                to, reason = NOT_KNOWN, "The chat's own records could not be read."
            else:
                to = what_became(host, chat.worker_key, send.provider_id or "")
                reason = "" if to != NOT_KNOWN else "The runner stopped while it was being written."
        if to == WAITING:
            step = self._back_to_waiting(send)
        elif to == NOT_KNOWN:
            step = _not_known(send, reason)
        else:
            step = (records.move(send, to, reason),)
        await self._moved(Step(step, durable=True))
        return True

    # --- what the agents do -------------------------------------------------

    def _note(self, account: str, key: str | None) -> None:
        self._happened.add((account, key))
        self._something_happened.set()

    async def _follow(self) -> None:
        """Save how each chat is doing, and look for read messages, after whatever it reports."""
        while True:
            await self._something_happened.wait()
            self._something_happened.clear()
            happened, self._happened = self._happened, set()
            for account in {account for account, _ in happened}:
                keys = {key for of, key in happened if of == account and key is not None}
                try:
                    if (host := self.hosts.get(account)) is not None:
                        everything = (account, None) in happened
                        await self._write_chats(account, host, None if everything else keys)
                except Exception:
                    log.exception("could not save how the chats of %s are doing", account)
            self._try_now.set()

    async def _write_chats(self, account: str, host: Host, keys: set[str] | None = None) -> None:
        """Save what the connection says of these workers, or of all, where it is news. A turn
        that was cut is saved in the same step, as a reason to wake the chat."""
        if keys is None or any((account, key) not in self._chat_of for key in keys):
            rows = await asyncio.to_thread(
                records.chats, self.saver, "account = ? AND worker_key IS NOT NULL", (account,)
            )
            for chat in rows:
                self._chat_of[account, chat.worker_key or ""] = chat.id
                if chat.view and chat.known:
                    self._views[chat.id] = chat.view
        if keys is None:
            keys = {key for of, key in self._chat_of if of == account}
        changes: list[Statement] = []
        cuts = set()
        # Until it is known why a program ended, its chat stays as it was.
        workers = host.snapshot_of([key for key in keys if not host.is_ending(key)])
        ended = {key: host.cut_of(key) for key in workers}  # at one moment with its reason
        for key, row in workers.items():
            chat_id = self._chat_of.get((account, key))
            if chat_id is None:
                continue
            cut = ended[key]
            if cut is not None and (chat_id, cut[0]) not in self._cuts_saved:
                told = await asyncio.to_thread(self._cut, chat_id, account, key, row, *cut)
                changes += told
                cuts.add((chat_id, cut[0]))
                if told:
                    self._views.pop(chat_id, None)
            seen_at = row.pop("last_activity_at", 0.0)
            view = json.dumps(row, sort_keys=True)
            if self._views.get(chat_id) != view:
                self._views[chat_id] = view
                changes.append(moves.session_changed(chat_id, account, key, row["session_id"]))
                changes.append(
                    moves.chat_change(
                        chat_id, account, key, row, view, seen_at, key in host.set_aside, self.boot
                    )
                )
        owed = []
        for key, session, note in host.owed_lost_background():
            chat_id = self._chat_of.get((account, key))
            if chat_id is not None and not host.is_ending(key):
                what = f"{session}:{note['at']}"
                changes += waking.noticed(chat_id, waking.BACKGROUND, what, note["at"], note)
                owed.append((key, note))
        if changes:
            now = len(host.cut_by_a_restart())
            changes.append(
                Statement(
                    "UPDATE core_joined SET would_cut = ? WHERE account = ? AND would_cut <> ?",
                    (now, account, now),
                    ANY_NUMBER,
                )
            )
            try:
                await self._save(Step(tuple(changes)))
            except BaseException:
                self._views.clear()  # nothing of it is sure to be saved
                raise
        self._cuts_saved |= cuts
        for key, note in owed:
            host.settle_lost_background(key, note)
        for key in keys:
            if (chat_id := self._chat_of.get((account, key))) in self._unread:
                await self._check_read(chat_id)

    def _cut(
        self, chat_id: str, account: str, key: str, row: dict[str, Any], turn: str, began: float
    ) -> list[Statement]:
        """A turn that nothing runs any more, if this core had anything to do with it."""
        if waking.was_noticed(self.saver, chat_id, waking.CUT, turn):
            return []
        chat = records.chat_by_id(self.saver, chat_id)
        if chat is None or (chat.account, chat.worker_key) != (account, key):
            return []  # the chat has moved on, and what its earlier program did is not its own
        if chat.working_since is None and not self.saver.read(
            "SELECT 1 FROM core_sends WHERE chat = ? AND attempt > 0 AND changed_at >= ?",
            (chat_id, began),
        ):
            return []
        how = waking.DIED
        if chat.boot is not None and chat.boot != self.boot:
            how = waking.COMPUTER
        elif chat.orderly_stop:
            how = waking.UPDATE
        looped = how == waking.DIED and waking.woken_in_turn(self.saver, chat_id, began)
        detail = {"how": how, "why": row.get("exit_reason") or ""}
        return list(waking.noticed(chat_id, waking.CUT, turn, began, detail, looped=looped))

    async def _check_read(self, chat_id: str) -> bool:
        """Mark the messages that the chat's log proves to be read. False: it cannot be read."""
        chat = await asyncio.to_thread(records.chat_by_id, self.saver, chat_id)
        rows = await asyncio.to_thread(
            records.sends,
            self.saver,
            "state IN ('handing over', 'taken', 'not known') AND provider_id IS NOT NULL",
        )
        present = await self._present_chats({row.chat for row in rows})
        # Only settlement may finish a start before its chat has been linked.
        rows = [
            row
            for row in rows
            if present[row.chat] == chat_id
            and not (row.kind == records.START and row.state == HANDING_OVER)
        ]
        if not rows or chat is None:
            self._unread.discard(chat_id)
            self._logs.pop(chat_id, None)
            return True
        host = self.hosts.get(chat.account)
        if host is None:
            return False
        logs = self._logs.setdefault(chat_id, {})
        try:
            for row in rows:
                if row.file and Path(row.file) not in logs:
                    logs[Path(row.file)] = LogReader(Path(row.file), row.place or 0)
            if chat.session:  # /clear goes on in a new log, and a new chat has none at first
                now = await asyncio.to_thread(host.log_of, chat.session)
                if now is not None and now not in logs:
                    logs[now] = LogReader(now, 0)
            for reader in tuple(logs.values()):
                await asyncio.to_thread(reader.read_on)
        except OSError:
            log.warning("could not read the log of chat %s", chat_id, exc_info=True)
            return False
        for row in rows:
            for path, reader in tuple(logs.items()):
                if (place := reader.ids.get(row.provider_id or "")) is not None:
                    await self._moved(Step(_read(row, path, place)))
                    break
            else:
                if row.state == TAKEN and row.boot != self.boot:
                    await self._moved(Step(_not_known(row, COMPUTER_STOPPED)))
        return True


def _read(send: Send, path: Path, place: int) -> tuple[Statement, ...]:
    """It was read after all, so a waiting "Send again" of it does not go."""
    # Claude may have read it in a later session. A Codex log's name holds more than its session.
    session = send.session if path.name.startswith("rollout-") else path.stem
    return (
        records.move(send, READ, session=session, file=str(path), read_place=place),
        Statement(
            "UPDATE core_sends SET state = 'cancelled', changed_at = ?, reason = ?"
            " WHERE again_of = ? AND state = 'waiting'",
            (time.time(), READ_AFTER_ALL, send.id),
            ANY_NUMBER,
        ),
        waking.quoted_are_read(send),
    )


def _not_known(send: Send, why: str) -> tuple[Statement, ...]:
    return records.move(send, NOT_KNOWN, why), waking.quoted_not_known(send)


async def _until_stopped(runner: Runner) -> None:
    task = asyncio.ensure_future(runner.run())
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, task.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await task


def main() -> int:
    """``python -m agentdeck.core.runner``: started so, and not through the ``agentdeck``
    command, which would load the whole deck."""
    ensure_local_bin_on_path()
    raise_open_file_limit()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    install_redaction_filter()
    initialize_error_reporting("runner")
    config = load_config(config_path())
    database = Path(config.history.db_path).expanduser()
    ready(database)
    lock = AgentsLock(database)
    lock.take()
    log.info("the runner owns the agents")
    connections: dict[str, Callable[[], Host]] = {}
    if config.inject.enabled:
        connections |= claude_hosts(config)
        connections |= codex_hosts(config, Saver(database, records.FORMS))
    else:
        # Joining alone may wake a chat whose turn was cut, so sending off means nobody.
        log.warning("sending is off ([inject]): the runner joins no agents")
    runner = Runner(
        database,
        connections,
        rules=Rules(Saver(database, records.FORMS), config),
        nudges=RestartNudgeRegistry(config.restart_nudge.path, ttl_s=config.restart_nudge.ttl_s),
        link=partial(asking.serve, scopes=scope_ledger(config)),
    )
    asyncio.run(_until_stopped(runner))
    lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
