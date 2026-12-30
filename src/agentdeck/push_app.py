"""The Android app's notifications (#4900).

The app's WebView has no ``PushManager``, so the app asks the deck for its notifications
itself: it long-polls ``/push/app/poll`` while it is open and can show them. This module
holds what that needs, in memory: a short log of the notes and clears the deck sent, and
which of them the app has shown.

One lock guards everything here. A note is ``waiting`` while an app that polled lately
may take it, ``app`` once the app acknowledged it (by asking for what comes after it),
and ``web`` when the web push to Android browsers took it instead: no app polled lately,
or the app did not acknowledge in time. A ``web`` note is never handed to the app, and an
``app`` one is never web-pushed to an Android browser, so a phone with both the app and
the installed web app shows each note once. Clears are handed to the app always.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

LOG_SIZE = 200
LISTENING_SECONDS = 70.0  # a poll this recent: the app is there to take a note
ACK_SECONDS = 20.0  # how long a send waits for the app before the web push takes the note

WAITING, APP, WEB = "waiting", "app", "web"


@dataclass
class _Entry:
    id: int
    note: dict | None = None  # {title, body, url, tag}
    clear: list[str] | None = None
    state: str = WEB
    new_tag: bool = False  # its tag was not open before it


@dataclass
class PollAnswer:
    boot: str
    cursor: int
    entries: list[dict] = field(default_factory=list)
    open_tags: list[str] | None = None  # None: not known yet, so the app closes nothing
    started_listening: bool = False

    def as_json(self) -> dict:
        return {
            "boot": self.boot,
            "cursor": self.cursor,
            "entries": self.entries,
            "open": self.open_tags,
        }


def note_tag(message: dict) -> str:
    """The tag a device shows a note under, as ``sw.js`` picks it."""
    return str(message.get("tag") or message.get("url") or "agentdeck")


class AppRelay:
    def __init__(self, *, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._acked = threading.Condition(self._lock)
        self.boot = uuid.uuid4().hex
        self._log: deque[_Entry] = deque(maxlen=LOG_SIZE)
        self._last_id = 0
        self._last_poll: float | None = None
        self._open: set[str] = set()  # tags sent and not cleared, on any device
        self._seeded = False  # until then an earlier version may have sent more (#6659)
        self._android_web: set[str] = set()  # tags an Android browser was pushed
        # Endpoints with no platform yet that were pushed each tag: one may say it runs on
        # Android before the tag's clear, which must still reach it.
        self._unknown_web: dict[str, set[str]] = {}
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def seed(self, open_tags: set[str]) -> None:
        """Notes the deck sent before it started and has not cleared. Whether an Android
        browser got them is not known, so their clears go to Android browsers too."""
        with self._lock:
            self._seeded = True
            self._open |= set(open_tags)
            self._android_web |= set(open_tags)

    def _listening(self) -> bool:
        return self._last_poll is not None and (self._clock() - self._last_poll < LISTENING_SECONDS)

    def listening(self) -> bool:
        with self._lock:
            return self._listening()

    def _append(self, entry: _Entry) -> None:
        self._log.append(entry)
        for loop, event in self._waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # a closed loop: its poll is gone
                pass
        self._waiters.clear()

    def add_note(self, message: dict) -> _Entry:
        with self._lock:
            self._last_id += 1
            tag = note_tag(message)
            entry = _Entry(
                self._last_id,
                note=dict(message),
                state=WAITING if self._listening() else WEB,
                new_tag=tag not in self._open,
            )
            self._open.add(tag)
            self._append(entry)
            return entry

    def wait_for_app(self, entry: _Entry, timeout: float | None = None) -> bool:
        """Wait for the app to acknowledge a ``waiting`` note. True when it did; else the
        note becomes ``web`` in the same locked step, and the app never gets it. An app
        that did not answer counts as gone until it polls again, so the notes after this
        one go to the browsers at once instead of each waiting in turn."""
        with self._lock:
            self._acked.wait_for(
                lambda: entry.state != WAITING, ACK_SECONDS if timeout is None else timeout
            )
            if entry.state == WAITING:
                entry.state = WEB
                self._last_poll = None
            return entry.state == APP

    def undelivered(self, entry: _Entry) -> None:
        """No device took the note: its tag is not open, unless it was before."""
        with self._lock:
            if entry.new_tag and entry.note is not None:
                self._open.discard(note_tag(entry.note))

    def android_pushed(self, tag: str) -> None:
        with self._lock:
            self._android_web.add(tag)

    def unknown_pushed(self, tag: str, endpoints: list[str]) -> None:
        with self._lock:
            self._unknown_web.setdefault(tag, set()).update(endpoints)

    def add_clear(self, tags: list[str]) -> tuple[list[str], dict[str, list[str]]]:
        """Log a clear for the app. Return the tags every Android browser must be told,
        and per endpoint the tags it was pushed while its platform was not known."""
        with self._lock:
            self._last_id += 1
            self._append(_Entry(self._last_id, clear=list(tags)))
            self._open -= set(tags)
            android = [tag for tag in tags if tag in self._android_web]
            self._android_web -= set(tags)
            by_endpoint: dict[str, list[str]] = {}
            for tag in tags:
                for endpoint in sorted(self._unknown_web.pop(tag, ())):
                    by_endpoint.setdefault(endpoint, []).append(tag)
            return android, by_endpoint

    def take(
        self,
        boot: str | None,
        after: int | None,
        waiter: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None,
    ) -> PollAnswer:
        """One poll's answer. Stamping the poll, acknowledging what it has, and picking
        what to hand it are one locked step, so a send lands wholly before or after it.
        With nothing to hand, ``waiter`` is woken by the next entry."""
        with self._lock:
            started = not self._listening()
            self._last_poll = self._clock()
            open_tags = sorted(self._open) if self._seeded else None
            answer = PollAnswer(self.boot, self._last_id, open_tags=open_tags)
            answer.started_listening = started
            if boot != self.boot or after is None or after > self._last_id:
                # A new app, or a deck that restarted: start from now, replay nothing,
                # except a note still waiting for an app (one that went before this one
                # polled): the cursor stops short of it, so the next poll takes it.
                waiting = [entry.id for entry in self._log if entry.state == WAITING]
                if waiting:
                    answer.cursor = waiting[0] - 1
                return answer
            acked = False
            for entry in self._log:
                if entry.id <= after and entry.state == WAITING:
                    entry.state = APP
                    acked = True
            if acked:
                self._acked.notify_all()
            for entry in self._log:
                if entry.id <= after:
                    continue
                if entry.clear is not None:
                    answer.entries.append({"id": entry.id, "clear": entry.clear})
                elif entry.state == WAITING:
                    answer.entries.append({"id": entry.id, **(entry.note or {})})
            if answer.entries:
                answer.cursor = answer.entries[-1]["id"]
            elif waiter is not None:
                self._waiters.append(waiter)
            return answer

    def drop_waiter(self, waiter: tuple[asyncio.AbstractEventLoop, asyncio.Event]) -> None:
        with self._lock:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
