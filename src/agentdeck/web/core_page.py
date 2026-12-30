"""The chat page on the new core (#6692), while the new core is the chosen one.

Pages ask today's message queue and today's Claude client. The two classes here answer the same
questions from the core's rows, through the door, so that the pages stay as they are. Later
parts of #6661 take the old ones away, and these with them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from ..action_context import current_client_action_id
from ..config import AppConfig
from ..core import records
from ..core.door import (
    Door,
    OtherContent,
    Refused,
    can_repeat,
    shown_words,
)
from ..core.ownership import saved_mode
from ..inject import (
    InjectionService,
    InjectionStatus,
    _ObservedMessage,
    cleanup_uploaded_files,
)
from ..models import (
    ROLE_CAPABILITIES,
    SNAPSHOT_FORK_V1,
    SNAPSHOT_MODEL_SWITCH_V1,
    SNAPSHOT_REWIND_V1,
    SNAPSHOT_ROLE_V1,
    InjectResult,
)
from ..providers.claude_code.worker_client import ClaudeWorkerClient, _entry
from ..providers.codex.runtime_client import CodexRuntimeClient
from ..runtime_socket import RUNNER_PATHS, runner_socket_path, runtime_socket_path
from ..saving import SaveError, rings

log = logging.getLogger(__name__)

NO_REWIND = "Taking a message back out of a chat does not work with the new core yet."
NO_RUNNER = "The agents cannot be reached right now. Your answer was not sent: send it again soon."
BEING_GIVEN = "It was still being given to the agent."
NO_EFFORT = "A running Claude chat keeps its effort. Nothing was sent."
# How long an answer or a check waits to hear what became of a message. The message goes on.
SETTLED_WITHIN_S = 10.0


def open_door(config: AppConfig) -> Door | None:
    """The door, or None while today's core is the chosen one. Asked once, at the start."""
    database = Path(config.history.db_path).expanduser()
    if saved_mode(database) != records.NEW:
        return None
    return Door(database)


@dataclass(frozen=True)
class PageMessage:
    """One message under way or ended, as ``partials/pending_message.html`` draws it."""

    id: int
    client_action_id: str
    text: str
    created_at: datetime
    state: str
    shown: str
    repeatable: bool
    images: tuple = ()
    files: tuple = ()
    reason: str = ""
    failed_repeat = False
    is_pending = True
    is_unacknowledged = False


@dataclass(frozen=True)
class PageStatus(InjectionStatus):
    sending: bool = False
    settled: bool = False


async def watch_waits(door: Door, changed: Callable[[], None]) -> None:
    """A read or dismissal may change only a send. The bell also covers a missed
    notification and a runner going silent, even when no chat changes."""

    def read():
        moved, reached = door.saver.moved_since(number, ("core_chat", "core_send", "core_account"))
        live = door.saver.read(
            "SELECT account FROM core_joined WHERE alive_at > ?",
            (time.time() - records.ALIVE_FOR_S,),
        )
        return moved, reached, set(live)

    number, accounts = 0, None
    async for _ in rings(door.database):
        try:
            moved, number, live = await asyncio.to_thread(read)
        except Exception:
            log.exception("could not read changes to Work waits")
            number, accounts = 0, None
            changed()
            continue
        if moved or live != accounts:
            changed()
        accounts = live


class CoreMessages(InjectionService):
    """Today's queue as the pages know it, with the core's rows behind it."""

    saves_at_once = True

    def __init__(self, door: Door, chat_of: Callable[[str], str], *args: Any, **also: Any) -> None:
        super().__init__(*args, **also)
        self.door = door
        self._chat_of = chat_of
        self._settling: threading.Thread | None = None

    def status(self, session_key: str) -> PageStatus | None:
        chat_id = self._chat_of(session_key)
        rows = self.door.open_sends(chat_id)
        now = time.time()
        if any(row.state == records.WAITING and row.deadline_at <= now for row in rows):
            self._settle_soon()
        if not rows:
            return None
        chat = self.door.chat(chat_id)
        working = chat.working if chat else None
        items = tuple(
            PageMessage(
                id=row.number,
                client_action_id=row.id,
                text=row.text or "(The words of this message were not kept.)",
                created_at=datetime.fromtimestamp(row.created_at, UTC),
                state="failed" if row.state == records.NOT_SENT else "accepted",
                shown=shown_words(row, working=working),
                repeatable=row.text is not None and can_repeat(row, working=working),
                images=tuple(Path(name) for name in row.paths[0]),
            )
            for row in rows
        )
        under_way = [row for row in rows if row.state in records.UNDER_WAY]
        sending = any(row.state != records.TAKEN for row in under_way)
        return PageStatus(
            state="running" if sending else "complete",
            items=items,
            session_key=session_key,
            sending=sending,
            settled=not under_way,
        )

    def unread_sessions(self) -> tuple[str, ...]:
        waiting = [self.door.chat(chat_id) for chat_id in self.door.unacknowledged()]
        return tuple(f"{chat.account}:{chat.session}" for chat in waiting if chat)

    def _settle_soon(self) -> None:
        """Pages ask how things stand on the event loop, where nothing may wait for the disk. The
        page asks again in a second and finds it settled."""

        def settle() -> None:
            try:
                self.door.settle_overdue()
            except Exception:
                log.exception("could not settle a message that waited too long")

        if self._settling is None or not self._settling.is_alive():
            self._settling = threading.Thread(target=settle, name="core-settle", daemon=True)
            self._settling.start()

    def observe_transcript(self, session_key: str, events) -> dict[int, _ObservedMessage]:
        """Which sends each line proves to be read: by their ids, never by their words."""
        events = [event for event in events if event.message_ids]
        if not events:
            return {}
        given = [name for event in events for name in event.message_ids]
        sends = self.door.by_provider_id(self._chat_of(session_key), given)
        links = {}
        for event in events:
            found = [
                (sends[name].number, sends[name].id) for name in event.message_ids if name in sends
            ]
            if found:
                links[event.seq] = _ObservedMessage(*found[0], event.ts, b"", also=tuple(found[1:]))
        return links

    def turn_on_record(self, session_key: str) -> bool:
        """Saved with the handing over, so it holds before the scans show the chat at work."""
        chat = self.door.chat(self._chat_of(session_key))
        return chat is not None and chat.working_since is not None

    def awaits_answer(self, session_key: str) -> bool:
        status = self.status(session_key)
        return status is not None and not status.settled

    def can_queue(self, session_key: str) -> bool:
        status = self.status(session_key)
        return status is not None and status.sending

    async def start(
        self, account, session, provider, message, images=None, *, files=None, effort=None,
        client_action_id=None, dispatch=None, delivery_notice=None, **also,
    ) -> InjectResult:  # fmt: skip
        if not self.config.enabled:
            return InjectResult(False, "message injection is disabled")
        chat_id = self._chat_of(session.key)
        chat = await asyncio.to_thread(self.door.chat, chat_id)
        if effort and (chat is None or effort != chat.effort):
            if account.provider_id != "codex":
                return InjectResult(False, NO_EFFORT)
        else:
            effort = None
        message = message.strip()
        if self.config.too_long(message):
            return InjectResult(False, "message is too long")
        if effort:  # a Codex chat changes in place, for this turn and those after it
            changed = await provider.set_model(account, session, model=None, effort=effort)
            if not changed.accepted:
                return changed
        send_id = client_action_id or uuid.uuid4().hex

        def save() -> None:
            for refused in self.door.refused_with_notes(chat_id):
                self.release_notes(refused)
            notes = self.claim_notes(session.key, send_id, message, files or [])
            try:
                self.door.send(
                    send_id, chat=chat_id, sender="deck" if dispatch else "person", text=message,
                    images=images or (), files=files or (), notes=notes,
                )  # fmt: skip
            except Refused:
                if self.door.send_of(send_id) is None:
                    self.release_notes(send_id)
                raise

        try:
            await asyncio.to_thread(save)
        except Refused as exc:
            return InjectResult(False, str(exc))
        except SaveError as exc:
            log.exception("it is not known whether a message to %s was saved", session.key)
            reason = f"It is not known whether this was saved: {exc}"
            return InjectResult(False, reason, write_uncertain=True)
        cleanup_uploaded_files(images or ())  # the core has copies of its own
        self._on_change(session.key)
        if delivery_notice:
            delivery_notice("Accepted")  # today's queue's word: the core brings it on from here
        return InjectResult(True)

    def find_item(self, session_key: str, action_id: str) -> PageMessage | None:
        """How the message stands, whichever leg of the chat it went to. One that the core has
        saved is its to bring on, so it counts as accepted from then on."""
        row = self.door.send_of(action_id)
        if row is None:
            return None
        ended = (records.NOT_SENT, records.CANCELLED, records.DISMISSED)
        return PageMessage(
            id=row.number,
            client_action_id=row.id,
            text=row.text or "",
            created_at=datetime.fromtimestamp(row.created_at, UTC),
            state="observed" if row.state == records.READ
            else "failed" if row.state in ended else "accepted",
            shown="",
            repeatable=False,
            reason=row.reason,
        )  # fmt: skip

    async def wait_for_delivery(self, session_key: str) -> None:
        """Until nothing of the chat waits for the runner, or a short while."""
        rows = await asyncio.to_thread(self.door.open_sends, self._chat_of(session_key))
        async with asyncio.TaskGroup() as tasks:
            for row in rows:
                tasks.create_task(self.door.settled(row.id, SETTLED_WITHIN_S))

    async def confirm_from_transcript(self, account, session, provider, item) -> None:
        """Nothing to look for: the runner proves the reading by the message's id."""


class _ThroughTheDoor:
    """What a client of either program asks of the door."""

    door: Door
    account: Any
    refresh: Callable[..., Any]
    _make_client: Callable[[], httpx.AsyncClient]
    # Whether the chat's turn runs, or None when this client does not have the chat.
    _works: Callable[[str], bool | None]

    def _use_the_door(self, door: Door) -> None:
        self.door = door
        self._new_transport = lambda: httpx.AsyncHTTPTransport(
            uds=str(runner_socket_path()), limits=httpx.Limits(keepalive_expiry=2.0)
        )
        self._http = self._make_client()
        self._chats: dict[str, records.Chat] = {}
        self._read_to = 0

    async def _news(self) -> set[str]:
        """Read the chats whose records moved, and say which did."""
        chats, moved, number = await asyncio.to_thread(
            self.door.chats_moved, self.account.key, self._read_to
        )
        for chat_id in moved:  # one that went to another account is not in ``chats``
            self._chats.pop(chat_id, None)
        self._chats |= {chat.id: chat for chat in chats if chat.view and chat.worker_key}
        self._read_to = number
        return moved

    async def watch(self) -> None:
        async for _ in rings(self.door.database):
            try:
                await self.refresh()
            except Exception:
                log.exception("could not read how the chats of %s are doing", self.account.key)

    def _chat_of_key(self, key: str) -> str | None:
        return self.door.chat_of_worker(self.account.key, key)

    async def _say(self, send_id: str, key: str, text: str, images: list[Path]) -> InjectResult:
        if (chat := await asyncio.to_thread(self._chat_of_key, key)) is None:
            return InjectResult(False, "this session is not a deck-owned worker")
        put = partial(self.door.send, send_id, chat=chat, sender="deck", text=text, images=images)
        return await self._told(send_id, put, waits=False)

    async def _told(self, send_id: str, put: Callable[[], Any], *, waits: bool) -> InjectResult:
        """Save it, and hear what became of it. A start is waited for to its end, because its
        caller needs the new session; anything else is accepted once it is saved."""
        try:
            await asyncio.to_thread(put)
        except OtherContent:
            return InjectResult(False, "delivery_id_conflict")
        except Refused as exc:
            return InjectResult(False, str(exc))
        except SaveError as exc:
            log.exception("it is not known whether %s was saved", send_id)
            reason = f"It is not known whether this was saved: {exc}"
            return InjectResult(False, reason, write_uncertain=True)
        row = await self.door.settled(send_id, None if waits else SETTLED_WITHIN_S)
        await self.refresh()
        if row is None:
            return InjectResult(True)
        return self._result(row, waits=waits)

    @staticmethod
    def _result(row: records.Send, *, waits: bool = False) -> InjectResult:
        if row.state in (records.TAKEN, records.READ):
            return InjectResult(True, session_id=row.session)
        unsure = row.state == records.NOT_KNOWN
        return InjectResult(
            False, row.reason, row.session if unsure and waits else None, write_uncertain=unsure
        )

    async def answer(
        self, session_id: str, interaction_id: str, *, answers: dict, decision: str | None = None
    ) -> InjectResult:
        chat = await asyncio.to_thread(
            self.door.chat_of_session, f"{self.account.key}:{session_id}"
        )
        if chat is None:
            return InjectResult(False, "this session is not a deck-owned worker")
        send_id = current_client_action_id() or uuid.uuid4().hex
        put = partial(
            self.door.answer, send_id, chat=chat, sender="person", question=interaction_id,
            answers=answers, decision=decision,
        )  # fmt: skip
        result = await self._told(send_id, put, waits=False)
        # Refused before it was saved: no row, and the reason says why.
        row = await asyncio.to_thread(self.door.send_of, send_id)
        if row is None or result.reason == "delivery_id_conflict":
            return result
        if row.state == records.WAITING:
            # No runner took it in time. Nothing tells the page how a row ends later, and its
            # claim would block every other answer, so the answer is taken back and refused.
            await asyncio.to_thread(self.door.cancel, send_id)
            row = await asyncio.to_thread(self.door.send_of, send_id)
        if row.state == records.CANCELLED:
            return InjectResult(False, NO_RUNNER)
        if row.state == records.HANDING_OVER:
            return InjectResult(False, BEING_GIVEN, write_uncertain=True)
        return self._result(row)

    async def wait_for_turn(self, session_id: str, *, timeout_s: float | None) -> InjectResult:
        """Until the chat's turn ends, which it cannot before the chat has its message."""
        session_key = f"{self.account.key}:{session_id}"

        def waits() -> bool:
            chat = self.door.chat_of_session(session_key)
            sends = self.door.open_sends(chat) if chat else []
            return any(send.state in (records.WAITING, records.HANDING_OVER) for send in sends)

        try:
            async with asyncio.timeout(timeout_s):
                async for _ in rings(self.door.database, look_every_s=30.0):
                    if await asyncio.to_thread(waits):
                        continue
                    await self.refresh()
                    works = self._works(session_id)
                    if works is None:
                        return InjectResult(False, "this session is not a deck-owned worker")
                    if not works:
                        break
        except TimeoutError:
            return InjectResult(False, "The turn timed out", session_id=session_id)
        return InjectResult(True, session_id=session_id)

    async def _state_of(self, delivery_id: str) -> str | None:
        send = await asyncio.to_thread(self.door.send_of, delivery_id)
        return send.state if send is not None else None

    async def delivery_absent(self, session_id: str, key: str, delivery_id: str) -> bool:
        return await self._state_of(delivery_id) is None

    async def delivery_spent(self, provider: str, session_id: str, delivery_id: str) -> bool:
        return await self._state_of(delivery_id) not in (None, records.NOT_SENT)

    async def delivered(self, session_id: str, delivery_id: str) -> bool:
        return await self._state_of(delivery_id) in (records.TAKEN, records.READ)


class CoreClient(_ThroughTheDoor, ClaudeWorkerClient):
    """One account's Claude chats as the runner last saved them. Messages, starts and answers go
    through the door; what is done at once goes over the runner's private link."""

    NO_REWIND = NO_REWIND

    def __init__(self, door: Door, account, **also: Any) -> None:
        super().__init__(account, **also)
        self._use_the_door(door)
        # Each chat taken in: its session, and whether its program runs.
        self._taken_in: dict[str, tuple[str | None, bool]] = {}

    async def probe(self) -> bool:
        await self.refresh()
        return self.available

    async def refresh(self) -> bool:
        moved = await self._news()
        first, self.available, self.answered = not self.available, True, True
        if not moved and not first:
            return False
        # Only the chats that moved: there are thousands, and something moves every second.
        owned, changed = dict(self._owned), set()
        for chat_id in self._chats.keys() | moved if first else moved:
            before, ran = self._taken_in.pop(chat_id, (None, False))
            was = owned.pop(before, None)
            now, runs = None, False
            if chat := self._chats.get(chat_id):
                worker = json.loads(chat.view or "{}")
                now, runs = worker.get("session_id"), bool(worker.get("live"))
                self._taken_in[chat_id] = now, runs
                if now:
                    owned[now] = _entry(chat.worker_key or "", worker)
                    if token := worker.get("session_token"):
                        self._on_session_token(token, now)
            self._live_workers += runs - ran
            if now != before or was != owned.get(now):
                changed |= {before, now} - {None}
        self._owned = owned
        self._capabilities = frozenset(capabilities())
        if changed or first:
            self._on_change(None if first else changed)
        return bool(changed) or first

    def _works(self, session_id: str) -> bool | None:
        entry = self._owned.get(session_id)
        return None if entry is None else bool(entry["turn_active"])

    async def _post(self, action: str, payload: dict, **also: Any) -> InjectResult:
        if action == "deliver":
            return await self._through_the_door(payload)
        if action == "rewind":
            return InjectResult(False, NO_REWIND)
        return await super()._post(action, payload, **also)

    async def _through_the_door(self, payload: dict) -> InjectResult:
        send_id = payload.pop("delivery_id", None) or uuid.uuid4().hex
        key, text = payload.pop("key"), payload.pop("message")
        images = [Path(name) for name in payload.pop("images")]
        fork = (payload.pop("fork_session_id", None), payload.pop("fork_at", None))
        if payload.pop("fresh"):
            if fork[0]:
                payload["fork"] = fork
            why = "side chat" if fork[0] else "start"
            put = partial(
                self.door.start, send_id, account=self.account.key, worker_key=key, sender="deck",
                text=text, images=images, why=why, **payload,
            )  # fmt: skip
        elif payload.get("require_idle"):
            return InjectResult(False, "The new core cannot wait for a quiet moment.")
        else:
            return await self._say(send_id, key, text, images)
        return await self._told(send_id, put, waits=True)

    async def interrupt(self, session_id: str, turn: float | None = None) -> InjectResult:
        """Stop the turn that this client knows of, or the one named, and no later one."""
        entry = self._owned.get(session_id)
        if entry is None:
            return InjectResult(False, "this session is not a deck-owned worker")
        opened = entry["turn_open_at"] if turn is None else turn
        which = {"session_id": session_id, "turn_open_at": opened}
        return await self._post("interrupt", {"key": entry["key"]} | which)


class CoreCodex(_ThroughTheDoor, CodexRuntimeClient):
    """One account's Codex chats, as ``CoreClient`` has Claude's."""

    def __init__(self, door: Door, account, **also: Any) -> None:
        super().__init__(account, **also)
        self._use_the_door(door)
        self._capabilities = frozenset(
            {
                SNAPSHOT_FORK_V1, SNAPSHOT_MODEL_SWITCH_V1, SNAPSHOT_ROLE_V1,
                *ROLE_CAPABILITIES.values(),
            }  # fmt: skip
        )

    @property
    def _base(self) -> str:
        return f"/codex/accounts/{self.account.label}"

    async def start(self) -> None:
        await self.refresh()

    async def refresh(self) -> set[str]:
        async with self._refresh_lock:
            before = dict(self._state)
            known = {chat.id: chat.worker_key for chat in self._chats.values()}
            moved = await self._news()
            for chat_id in moved:
                self._state.pop(known.get(chat_id) or "", None)
                if chat := self._chats.get(chat_id):
                    self._state[chat.worker_key or ""] = _thread(chat)
            on = await asyncio.to_thread(self.door.codex_switches, self.account.key)
            for thread, row in self._state.items():
                switches = {name: thread in threads for name, threads in on.items()}
                if row.items() >= switches.items():
                    continue
                self._state[thread] = row | switches
            changed = {
                thread
                for thread in before.keys() | self._state.keys()
                if before.get(thread) != self._state.get(thread)
            }
        for thread in changed:
            self._on_change(thread)
        return changed

    def _works(self, session_id: str) -> bool | None:
        return self.active_turn(session_id) is not None if self.owns(session_id) else None

    async def _post(self, action: str, payload: dict, **also: Any) -> InjectResult:
        send_id = current_client_action_id() or uuid.uuid4().hex
        images = [Path(name) for name in payload.pop("images", ())]
        if action in ("start", "start-web-only"):
            fork = (payload.pop("fork_thread_id", None), payload.pop("fork_turn_id", None))
            if fork[0]:
                payload["fork"] = fork
            put = partial(
                self.door.start, send_id, account=self.account.key, worker_key=send_id,
                sender="deck", text=payload.pop("message"), images=images,
                why="side chat" if fork[0] else "start", web_only=action != "start", **payload,
            )  # fmt: skip
            return await self._told(send_id, put, waits=True)
        if action in ("queue", "steer"):
            if effort := payload.get("effort"):
                changed = await self.set_model(payload["thread_id"], model=None, effort=effort)
                if not changed.accepted:
                    return changed
            return await self._say(send_id, payload["thread_id"], payload["message"], images)
        if action == "wait":
            return await self.wait_for_turn(payload["thread_id"], timeout_s=None)
        payload["key"] = payload.pop("thread_id")
        return await super()._post(action, payload, **also)

    async def answer(
        self, session_id: str, interaction_id: str, *, answers: dict, decision: str | None = None
    ) -> InjectResult:
        box = self.interaction(session_id)
        if not box or box.id != interaction_id:
            return InjectResult(False, "Question changed")
        if any(q.secret for q in box.questions):
            # No fence or replay on a lost response. The runner checks the live box.
            return await self._post(
                "private-answer",
                {
                    "thread_id": session_id,
                    "interaction_id": interaction_id,
                    "answers": answers,
                    "decision": decision,
                },
            )
        return await super().answer(session_id, interaction_id, answers=answers, decision=decision)

    async def interrupt(self, thread_id: str, turn: float | None = None) -> InjectResult:
        """Stop the turn that this client knows of, or the one named, and no later one."""
        opened = float(self.active_turn(thread_id) or 0) if turn is None else turn
        which = {"session_id": thread_id, "turn_open_at": opened}
        return await self._post("interrupt", {"thread_id": thread_id} | which)


def _thread(chat: records.Chat) -> dict[str, Any]:
    """The chat as today's runtime describes a Codex thread."""
    view = json.loads(chat.view or "{}")
    boxes = [box for name in ("pending_interaction", "open_questions") if (box := view.get(name))]
    works = view.get("turn_active")
    return {
        "active_turn": str(view["turn_open_at"]) if works else None,
        "status": "active" if works else "idle",
        "pending_ids": [box["id"] for box in boxes],
        "interaction": boxes[0] if boxes else None,
        "permission_prompts_available": True,
        "bypass_permissions_available": True,
        "role": chat.role,
    }


def capabilities() -> list[str]:
    """What today's connection can do, which is the runner's too, but for taking back."""
    from ..providers.claude_code.worker import SNAPSHOT_CAPABILITIES

    return [name for name in SNAPSHOT_CAPABILITIES if name != SNAPSHOT_REWIND_V1]


class BothPrograms(httpx.AsyncBaseTransport):
    """Today's program keeps the jobs, slots and secrets; the runner has what asks the agents."""

    def __init__(self) -> None:
        self._today = httpx.AsyncHTTPTransport(uds=str(runtime_socket_path()))
        self._runner = httpx.AsyncHTTPTransport(uds=str(runner_socket_path()))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        at_runner = request.url.path.startswith(RUNNER_PATHS)
        return await (self._runner if at_runner else self._today).handle_async_request(request)

    async def aclose(self) -> None:
        await self._today.aclose()
        await self._runner.aclose()
