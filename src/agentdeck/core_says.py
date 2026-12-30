"""What the new core's records say of the chats it runs, for ``chat_state`` (#6721)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .chat_state import Asked, CoreSays, NoCore, Turn, Work
from .core import records
from .saving import NotRead, Saver

ALIVE_FOR = timedelta(seconds=records.ALIVE_FOR_S)
# A runner that was silent for too long and goes on tells nobody that it is back.
LOOK_AGAIN = timedelta(minutes=1)

type Said = tuple[CoreSays | NoCore, datetime | None]


class CoreRecords:
    """Only for a deck whose chosen core is the new one. A failed read raises ``NotRead``."""

    def __init__(self, database: Path) -> None:
        self._saver = Saver(database, records.FORMS)

    def close(self) -> None:
        self._saver.close()

    def moved_since(self, number: int) -> tuple[set[str], bool]:
        """The chats of which it says something else now, and whether that may be all of them."""
        try:
            moved, _ = self._saver.moved_since(number, ("core_chat", "core_account"))
        except sqlite3.Error as exc:
            raise NotRead(str(exc)) from exc
        chats = {row.key for row in moved if row.kind == "core_chat"}
        return chats, any(row.kind == "core_account" for row in moved)

    def of(self, ids: Iterable[str], now: datetime) -> dict[str, Said]:
        """Its word on each chat that it has a record of, and when to look at that again."""
        try:
            alive = dict(self._saver.read("SELECT account, alive_at FROM core_joined"))
            chats = records.chats(
                self._saver, "id IN (SELECT value FROM json_each(?))", (json.dumps(list(ids)),)
            )
        except sqlite3.Error as exc:
            raise NotRead(str(exc)) from exc
        found: dict[str, Said] = {}
        for chat in chats:
            says, until = _says(chat), None
            if says is NoCore.UNREAD:
                until = now + LOOK_AGAIN
            elif isinstance(says, CoreSays):
                until = (_time(alive.get(chat.account)) or now) + ALIVE_FOR
            found[chat.id] = says, until
        return found


def _says(chat: records.Chat) -> CoreSays | NoCore:
    if chat.worker_key is None:
        return NoCore.NOT_ITS
    try:
        view = json.loads(chat.view or "null") if chat.known else None
        held = json.loads(chat.question or "null")
    except ValueError:
        view = None
    if not isinstance(view, dict):
        return NoCore.UNREAD
    since, seen = _time(chat.working_since), _time(chat.seen_at)
    turn = Turn(_time(view.get("turn_open_at")) or since or seen)
    return CoreSays(
        chat.session and f"{chat.account}:{chat.session}",
        # How a turn ended is told by the chat's own file.
        turn if view.get("turn_active") else Turn(),
        seen,
        _asked(held or view.get("open_questions")),
        bool(held),
        (Work(since, seen, sure=True),) if chat.background else (),
    )


def _asked(box: Mapping | None) -> Asked | None:
    """The first of its questions, or what else the agent waits for: a permission, a page."""
    if not box:
        return None
    prompts = [question["prompt"] for question in box.get("questions") or ()]
    text = next(iter(prompts), None) or box.get("message") or box.get("title") or ""
    return Asked(text, _time(box.get("asked_at")))


def _time(at: float | None) -> datetime | None:
    return datetime.fromtimestamp(at, UTC) if at else None
