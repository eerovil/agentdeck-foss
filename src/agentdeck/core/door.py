"""The door: how the web and services processes give the core a message and ask about it.

It saves and reads rows, and never touches an agent. A caller learns that a message is taken in
only when its row is on disk. All of it blocks, so call it through ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..chats import CoreChats
from ..providers.delivery import claude_refusal
from ..saving import (
    ANY_NUMBER,
    NotKnown,
    NotMatched,
    NotSaved,
    Saver,
    Statement,
    Step,
    Value,
    rings,
)
from ..session_secrets import parse_secret_command
from . import records, waits
from .records import (
    ANSWER,
    CANCELLED,
    DEADLINE_S,
    DISMISSED,
    FORMAT,
    MESSAGE,
    NOT_KNOWN,
    NOT_SENT,
    ROW_KEPT_S,
    START,
    TAKEN,
    WAITING,
    WAKE_UP,
    Chat,
    Send,
)

NEVER_SEEN = "never seen"
FATES_AT_ONCE = 100
UNACKNOWLEDGED_AFTER_S = 60.0
SENT_UNACKNOWLEDGED = "Sent; the agent never acknowledged it."


class Refused(Exception):
    """Nothing was saved, for the reason in the words."""


class OtherContent(Refused):
    """The id belongs to an earlier message with other words or for another chat."""


@dataclass(frozen=True)
class Fate:
    state: str
    reason: str = ""


def never_started(conn: sqlite3.Connection, send_id: str) -> bool:
    """Whether nothing was started under ``send_id``, for certain, asked inside the caller's
    transaction. The new core saves a start before it runs, and takes the id in again only then
    (``Door._take_in``). False too when it is not the core in use: its silence proves nothing."""
    try:
        return bool(
            conn.execute(
                "SELECT EXISTS (SELECT 1 FROM core_mode WHERE mode = ?) AND NOT EXISTS"
                " (SELECT 1 FROM core_sends WHERE id = ? AND state != ?)",
                (records.NEW, send_id, NOT_SENT),
            ).fetchone()[0]
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return False
        raise


class Door:
    def __init__(self, database: Path) -> None:
        self.database = database
        self.saver = Saver(database, records.FORMS)

    def send(
        self,
        send_id: str,
        *,
        chat: str,
        sender: str,
        text: str,
        kind: str = MESSAGE,
        question: str | None = None,
        again_of: str | None = None,
        images: Sequence[Path] = (),
        files: Sequence[Path] = (),
        notes: Sequence[str] = (),
    ) -> Fate:
        """Take in a message. The same id again gives how the first one stands."""
        return self._take_in(
            send_id, chat=chat, sender=sender, text=text, kind=kind, question=question,
            again_of=again_of, images=images, files=files, notes=notes,
            where=(
                "(EXISTS (SELECT 1 FROM core_chats WHERE id = ? AND session IS NOT NULL"
                " AND worker_key IS NOT NULL) OR EXISTS (SELECT 1 FROM core_sends"
                " WHERE chat = ? AND kind = 'start' AND state IN ('waiting', 'handing over')))"
            ),
            where_values=(chat, chat),
        )  # fmt: skip

    def answer(
        self, send_id: str, *, chat: str, sender: str, question: str,
        answers: Mapping[str, Sequence[str]], decision: str | None, text: str = "",
        also: tuple[Statement, ...] = (), session_key: str = "",
    ) -> Fate:  # fmt: skip
        """Take in an answer to the exact question ``question``. It never waits behind
        messages, and is never passed on as one."""
        current = self.chat(chat)
        if current and current.question:
            box = json.loads(current.question)
            if any(q.get("secret") for q in box.get("questions", ())):
                raise Refused("A private answer cannot be saved.")
        options = {"answers": {key: list(said) for key, said in answers.items()}}
        return self._take_in(
            send_id, chat=chat, sender=sender, text=text or "An answer", kind=ANSWER,
            question=question, options=options | {"decision": decision},
            where="EXISTS (SELECT 1 FROM core_chats WHERE id = ? AND session IS NOT NULL"
            " AND (? = '' OR account || ':' || session = ?))",
            where_values=(chat, session_key, session_key), also=also,
        )  # fmt: skip

    def start(
        self,
        send_id: str,
        *,
        account: str,
        worker_key: str,
        sender: str,
        text: str,
        images: Sequence[Path] = (),
        files: Sequence[Path] = (),
        also: tuple[Statement, ...] = (),
        **options: Any,
    ) -> Fate:
        """Take in the start of a chat's program. With a token that a chat reserved for its next
        session, it is that chat's move there; otherwise the start of a new chat."""
        if (earlier := records.send_by_id(self.saver, send_id)) is not None:
            chat = earlier.chat
        else:
            token = options.get("session_token")
            chat = (CoreChats(self.saver).moving_chat(token) if token else None) or uuid.uuid5(
                uuid.NAMESPACE_OID, f"core-start:{send_id}"
            ).hex
        # A chat the deck did not run has no row to mark; its token lets only one start through.
        marks = Statement(
            "UPDATE core_chats SET moving_to = ? WHERE id = ? AND moving_to IS NULL",
            (account, chat),
            ANY_NUMBER,
        )
        return self._take_in(
            send_id, chat=chat, sender=sender, text=text, kind=START, images=images, files=files,
            options={"account": account, "worker_key": worker_key} | options,
            where="NOT EXISTS (SELECT 1 FROM core_chats WHERE id = ? AND moving_to IS NOT NULL)",
            where_values=(chat,), also=(marks, *also),
        )  # fmt: skip

    def _take_in(
        self, send_id: str, *, chat: str, sender: str, text: str, kind: str,
        where: str, where_values: tuple[str, ...], question: str | None = None,
        again_of: str | None = None, images: Sequence[Path] = (), files: Sequence[Path] = (),
        notes: Sequence[str] = (), options: Mapping[str, Any] | None = None,
        also: tuple[Statement, ...] = (),
    ) -> Fate:  # fmt: skip
        try:
            secret = parse_secret_command(text) is not None
        except ValueError:
            secret = True  # a badly written one holds a secret too
        if secret:
            raise Refused("A secret is never saved. Nothing was sent.")
        if not send_id or not text.strip():
            raise Refused("A message needs an id and words.")
        dropped = claude_refusal(text) if kind != ANSWER else None
        if dropped and self._account_of(chat, options or {}).startswith("claude_code:"):
            raise Refused(dropped)
        asked = json.dumps(options, sort_keys=True) if options else None
        paths = [str(path) for path in (*images, *files)]
        present = records.send_by_id(self.saver, send_id)
        try:
            print_ = records.fingerprint(chat, text, paths, asked)
        except OSError as exc:
            if present is None:
                raise Refused(f"A file of this message cannot be read: {exc.strerror}") from exc
            print_ = ""  # its files are gone by now; the id alone says that it is here
        over: tuple[Statement, ...] = ()
        if present is not None:
            if kind != START or present.state != NOT_SENT:
                return self._as_first(present, print_)
            # Nothing was started, for certain, so asking again is a new try and not a repeat: the
            # Work Controller asks under the same id until the account has room.
            over = (
                Statement(
                    "DELETE FROM core_sends WHERE id = ? AND state = 'not sent' AND NOT EXISTS"
                    " (SELECT 1 FROM core_sends WHERE again_of = ?)",
                    (send_id, send_id),
                    1,
                ),
            )
        kept = self._keep(send_id, images) if images else []
        named = {"images": kept, "files": [str(path) for path in files]}
        now = time.time()
        row = (
            send_id, chat, sender, kind, text, json.dumps(named) if paths else None, print_,
            question, again_of, WAITING, FORMAT, now, now + DEADLINE_S[kind], now, asked,
            json.dumps(list(notes)) if notes else None,
        )  # fmt: skip
        insert = Statement(
            "INSERT INTO core_sends (id, chat, sender, kind, text, files, fingerprint, question,"
            " again_of, state, format, created_at, deadline_at, changed_at, options, note_ids)"
            f" SELECT {', '.join('?' * len(row))}"
            " WHERE EXISTS (SELECT 1 FROM core_mode WHERE mode = 'new')"
            " AND NOT EXISTS (SELECT 1 FROM core_given_up WHERE id = ?)"
            f" AND {where}",
            (*row, send_id, *where_values),
            1,
        )
        try:
            self.saver.save(Step((*over, insert, *also), durable=True))
        except (NotSaved, NotKnown) as exc:
            # The id was here already, or the answer was lost: the row tells which.
            present = records.send_by_id(self.saver, send_id)
            if present is None:
                if isinstance(exc, NotKnown):
                    raise
                raise Refused(self._why_not(send_id, chat, kind, exc)) from exc
            return self._as_first(present, print_)
        return Fate(WAITING)

    def _account_of(self, chat: str, options: Mapping[str, Any]) -> str:
        """The account whose agent gets the words, or nothing for a chat not known."""
        rows = self.saver.read("SELECT account FROM core_chats WHERE id = ?", (chat,))
        return options.get("account") or (rows[0][0] if rows else "")

    @staticmethod
    def _as_first(present: Send, print_: str) -> Fate:
        if print_ and present.fingerprint not in (print_, ""):
            raise OtherContent("This id was used for another message.")
        return _fate(present)

    def _keep(self, send_id: str, images: Sequence[Path]) -> list[str]:
        """Copies of the pictures, which stay as long as the words do. The caller's own copies
        are its to remove."""
        name = hashlib.sha256(send_id.encode()).hexdigest()[:32]
        folder = records.files_folder(self.database) / name
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        kept = []
        for number, path in enumerate(images):
            copy = folder / f"{number}-{path.name}"
            shutil.copy2(path, copy)
            kept.append(str(copy))
        return kept

    def _why_not(self, send_id: str, chat: str, kind: str, exc: Exception) -> str:
        if records.mode(self.saver) != records.NEW:
            return "The new core is not in use."
        if self.saver.read("SELECT 1 FROM core_given_up WHERE id = ?", (send_id,)):
            return "This message was given up before it arrived. Nothing was sent."
        record = records.chat_by_id(self.saver, chat)
        if kind == START:
            if isinstance(exc, NotMatched) and exc.index >= 2:
                return "This start reservation is no longer available."
            return "This chat is already moving to another session."
        if record is None or record.session is None or record.worker_key is None:
            return "The deck does not run this chat."
        if kind != MESSAGE:
            return f"This chat already has a waiting {kind}."
        return f"The message could not be saved: {exc}"

    def give_up(self, send_id: str) -> Fate:
        """The sender no longer wants ``send_id``. If it has not arrived, it is refused when it
        does; if it still waits, it is cancelled; otherwise how it stands. Safe to repeat."""
        given_up = Statement(
            "INSERT OR IGNORE INTO core_given_up SELECT ?, ?"
            " WHERE NOT EXISTS (SELECT 1 FROM core_sends WHERE id = ?)",
            (send_id, time.time(), send_id),
            ANY_NUMBER,
        )
        self.saver.save(Step((given_up,), durable=True))
        if records.send_by_id(self.saver, send_id) is None:
            return Fate(CANCELLED)
        return self.cancel(send_id)

    def last_repeat(self, old_id: str) -> str | None:
        rows = self.saver.read(
            "SELECT id FROM core_sends WHERE again_of = ? ORDER BY number DESC LIMIT 1", (old_id,)
        )
        return rows[0][0] if rows else None

    def send_again(self, old_id: str, *, seen: str | None = "") -> tuple[str, Fate]:
        """Send an old message's words as a new one, because the person asked: its id and how it
        stands. A second press finds the first one's, unless that was taken back. The old row and
        its proof stay; if it turns out to be read first, the new one is cancelled."""
        repeats = records.sends(self.saver, "again_of = ? ORDER BY number", (old_id,))
        if (live := self._repeat_of(repeats)) is not None:
            return live
        # Old callers do not name a predecessor. A press on a new page names
        # the last repeat it saw (None for the first), even after cancellation.
        if repeats and seen != "" and seen != repeats[-1].id:
            return repeats[-1].id, _fate(repeats[-1])
        old = records.send_by_id(self.saver, old_id)
        if old is None or old.text is None:
            raise Refused("The words of this message are no longer kept.")
        if not can_repeat(old, working=self._working(old)):
            raise Refused(f"This message is {old.shown_state}.")
        new_id = f"{old_id}:again" + (f"-{repeats[-1].number}" if repeats else "")
        images, files = old.paths
        try:
            fate = self.send(
                new_id, chat=old.chat, sender=old.sender, text=old.text, kind=old.kind,
                again_of=old_id, images=[*map(Path, images)], files=[*map(Path, files)],
            )  # fmt: skip
        except Refused:
            # The database allows one repeat: another press may have been first.
            repeats = records.sends(self.saver, "again_of = ? ORDER BY number", (old_id,))
            if (live := self._repeat_of(repeats)) is not None:
                return live
            raise
        if fate.state == CANCELLED:
            raise Refused("It was taken back meanwhile.")
        return new_id, fate

    @staticmethod
    def _repeat_of(repeats: list[Send]) -> tuple[str, Fate] | None:
        return next(((one.id, _fate(one)) for one in repeats if one.state != CANCELLED), None)

    def cancel(self, send_id: str) -> Fate:
        """Take back a message that still waits. Otherwise how it stands."""
        return self._change(send_id, (WAITING,), CANCELLED)

    async def settled(self, send_id: str, within: float | None = None) -> Send | None:
        """Wait until the runner has handed ``send_id`` over or ended it, and give its row. None:
        that did not happen ``within`` the time, and it may still happen."""
        try:
            async with asyncio.timeout(within):
                async for _ in rings(self.database, look_every_s=5.0):
                    await asyncio.to_thread(records.settle_overdue, self.saver)
                    send = await asyncio.to_thread(records.send_by_id, self.saver, send_id)
                    if send is not None and send.state not in (WAITING, records.HANDING_OVER):
                        return send
        except TimeoutError:
            pass
        return None

    def unacknowledged(self) -> dict[str, Send]:
        """The oldest message of each resting chat that its agent has not read in five minutes,
        by the chat: the person has to look at it."""
        old = records.sends(
            self.saver,
            "state = 'taken' AND kind = 'message' AND changed_at < ? ORDER BY number DESC",
            (time.time() - records.NEEDS_YOU_AFTER_S,),
        )
        named = {send.chat: self.chat(send.chat) for send in old}
        resting = {name for name, chat in named.items() if chat and chat.working is False}
        return {send.chat: send for send in old if send.chat in resting}

    def waits(self, chat: str) -> list[waits.Wait]:
        """What the chat waits for. Empty only when the core knows that it is nothing."""
        return waits.of_chat(self.saver, chat)

    def dismiss(self, send_id: str) -> Fate:
        """Put away a message the deck can do no more for. One that the agent may still read
        stays, and the answer is how it stands."""
        send = records.send_by_id(self.saver, send_id)
        if send is not None and not can_put_away(send, working=self._working(send)):
            return _fate(send)
        return self._change(send_id, (NOT_SENT, NOT_KNOWN, TAKEN), DISMISSED)

    def _working(self, send: Send) -> bool | None:
        chat = self.chat(send.chat)
        return chat.working if chat else None

    def _change(self, send_id: str, states: tuple[str, ...], to: str) -> Fate:
        while True:
            send = records.send_by_id(self.saver, send_id)
            if send is None:
                raise Refused("There is no such message.")
            if send.state not in states or send.format > FORMAT:
                return _fate(send)
            step = Step((records.move(send, to), records.moves_over()), durable=True)
            if records.moved(self.saver, step):
                return Fate(to)

    def fates(self, pressed: Mapping[str, float | None]) -> dict[str, Fate]:
        """How each message stands, by its id and the time of its press. A failed read raises
        for the whole question."""
        if len(pressed) > FATES_AT_ONCE:
            raise ValueError(f"at most {FATES_AT_ONCE} messages at a time")
        records.settle_overdue(self.saver)
        marks = ", ".join("?" * len(pressed))
        rows = records.sends(self.saver, f"id IN ({marks})", tuple(pressed))
        found = {send.id: _fate(send) for send in rows}
        closed = self.saver.read(
            f"SELECT id FROM core_given_up WHERE id IN ({marks})", tuple(pressed)
        )
        found.update((id, Fate(CANCELLED, "Given up")) for (id,) in closed)
        oldest = time.time() - ROW_KEPT_S
        return {
            send_id: found.get(send_id)
            # Older than the rows are kept: that it is missing says nothing.
            or Fate(NEVER_SEEN if at is not None and at > oldest else NOT_KNOWN)
            for send_id, at in pressed.items()
        }

    def open_sends(self, chat: str) -> list[Send]:
        """The chat's messages that a page still has to show: under way, or ended in a way that
        the person has not dealt with. It only reads: see ``settle_overdue``."""
        return records.sends(
            self.saver,
            "chat = ? AND (state NOT IN ('read', 'cancelled', 'dismissed', 'not sent')"
            " OR (state = 'not sent' AND changed_at > ?))"
            # An answer shows at its question, and a start as the chat that it makes.
            " AND kind IN ('message', 'wake-up')"
            # Sent again: the new one stands for it.
            " AND NOT EXISTS (SELECT 1 FROM core_sends again WHERE again.again_of = core_sends.id"
            " AND again.chat = core_sends.chat AND again.state != 'cancelled') ORDER BY number",
            (chat, time.time() - records.WORDS_KEPT_S),
        )

    def settle_overdue(self) -> None:
        records.settle_overdue(self.saver)

    def by_provider_id(self, chat: str, given: Sequence[str]) -> dict[str, Send]:
        """The chat's messages that Claude knows by these ids, by the id."""
        marks = ", ".join("?" * len(given))
        rows = records.sends(self.saver, f"chat = ? AND provider_id IN ({marks})", (chat, *given))
        return {row.provider_id or "": row for row in rows}

    def chats_moved(self, account: str, number: int) -> tuple[list[Chat], set[str], int]:
        """The account's chats whose record moved after ``number``, the ids of all chats that
        did, and the number to ask from next. 0 asks for all of them."""
        moved, reached = self.saver.moved_since(number, ("core_chat",))
        if number and not moved:
            return [], set(), reached
        keys = {item.key for item in moved}
        where, values = "account = ? AND view IS NOT NULL", (account,)
        if number:
            # Only those are read: this is asked after every save, and there are thousands of chats.
            # The plus keeps SQLite from finding them through all of the account's.
            where = "+" + where + " AND id IN (SELECT value FROM json_each(?))"
            values += (json.dumps(sorted(keys)),)
        return records.chats(self.saver, where, values), keys, reached

    def codex_switches(self, account: str) -> dict[str, set[str]]:
        """The account's Codex chats that have each permission switch on."""
        return {
            name: {
                key.removeprefix(f"{account}:")
                for (key,) in self.saver.read(f"SELECT session_key FROM {table}")
                if key.startswith(f"{account}:")
            }
            for name, (table, _) in records.CODEX_SWITCHES.items()
        }

    def chat_of_worker(self, account: str, worker_key: str) -> str | None:
        """The chat whose program this is, or is to be once it has started."""
        rows = self.saver.read(
            "SELECT id FROM core_chats WHERE account = ? AND worker_key = ? UNION ALL"
            " SELECT chat FROM core_sends WHERE kind = 'start' AND state IN ('waiting',"
            " 'handing over') AND json_extract(options, '$.account') = ?"
            " AND json_extract(options, '$.worker_key') = ?",
            (account, worker_key, account, worker_key),
        )
        return rows[0][0] if rows else None

    def chat_of_session(self, session_key: str) -> str | None:
        """The chat that works in this session now, or once did."""
        account, _, session = session_key.rpartition(":")
        rows = self.saver.read(
            "SELECT id FROM core_chats WHERE account = ? AND session = ? UNION ALL"
            " SELECT chat_id FROM chat_moves WHERE ? IN (from_session_key, to_session_key)",
            (account, session, session_key),
        )
        return rows[0][0] if rows else None

    def send_of(self, send_id: str) -> Send | None:
        return records.send_by_id(self.saver, send_id)

    def refused_with_notes(self, chat: str) -> list[str]:
        """The chat's messages that were not sent though they carried notes of the deck."""
        rows = self.saver.read(
            "SELECT id FROM core_sends WHERE chat = ? AND note_ids IS NOT NULL"
            " AND state IN ('not sent', 'cancelled')",
            (chat,),
        )
        return [row[0] for row in rows]

    def moves(self, chat: str) -> list[tuple[Value, ...]]:
        """A chat's moves between sessions, the first one first."""
        return self.saver.read(
            "SELECT n, from_session_key, from_line, to_session_key, to_line, at, why"
            " FROM chat_moves WHERE chat_id = ? ORDER BY n",
            (chat,),
        )

    def chat(self, chat_id: str) -> Chat | None:
        return records.chat_by_id(self.saver, chat_id)

    def chats(self) -> list[Chat]:
        return records.chats(self.saver)


def _fate(send: Send) -> Fate:
    return Fate(send.shown_state, send.reason)


def _unanswered(send: Send) -> bool:
    return send.state == TAKEN and time.time() - send.changed_at > UNACKNOWLEDGED_AFTER_S


def can_repeat(send: Send, *, working: bool | None) -> bool:
    """Whether a page offers "Send again": where the deck can do no more, and the message is
    still whole."""
    named = (name for kept in send.paths for name in kept)
    whole = send.kind in (MESSAGE, WAKE_UP) and all(Path(name).is_file() for name in named)
    return whole and can_put_away(send, working=working)


def can_put_away(send: Send, *, working: bool | None) -> bool:
    """Whether a page offers taking the message away: only where the deck can do no more. A chat
    that works, or may be working, may still read what it was sent."""
    return send.state in (NOT_SENT, NOT_KNOWN) or (_unanswered(send) and working is False)


def shown_words(send: Send, *, working: bool | None) -> str:
    """How a message under way or ended reads on a page."""
    if send.state == TAKEN and working is None:
        return "Sent; the deck has no contact with this chat right now"
    if _unanswered(send):
        return "Sent; the agent has not read it yet." if working else SENT_UNACKNOWLEDGED
    if send.state in (WAITING, records.HANDING_OVER):
        if working is None:
            return "On its way; the deck has no contact with this chat right now"
        return "On its way"
    if send.state == TAKEN:
        return "Sent; waiting for the agent to read it"
    if send.state == NOT_SENT:
        return f"Not sent. {send.reason}".strip()
    return f"It is not known whether the agent got this. {send.reason}".strip()
