"""A chat's lines in the order they happened, and who wrote each one (#6735).

A chat goes on in several sessions, one after another, and may come back to an earlier one. Its
story is cut into *stretches*: the lines of one session from the chat's arrival there until its
next arrival there, so that a line that came late stays with the lines it belongs to. Where the
moves were not saved, sessions follow each other whole.

A *block* is one drawn line. Its name never changes, its print tells what it looks like, and its
place (stretch, line) sorts it. Lines are read from the end back, a ``Part`` at a time; a part
holds every line between its first place and the place asked before.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ... import deck_notices
from ...chat_transcript import LegSwitch, chat_event_id, parse_chat_event_id
from ...chats import Chat, Move
from ...core import records
from ...models import Account, Session, TranscriptEvent
from ...note_text import split_notes, without_notes
from ...providers.base import DETAIL_WINDOW
from ...saving import (
    ANY_NUMBER,
    FormChange,
    NotMatched,
    NotRead,
    SaveError,
    Saver,
    Statement,
    Step,
)
from ...scheduled_messages import SCHEDULED_BATCH_PREFIX
from ...voice_lines import without_voice_line
from ...work_message import HEADER
from ..render import display_chat_message, render_leg_switch

YOU = "You"
AGENT = "Another agent"
START = "Start text"
OUTSIDE = "Written outside the deck"
UNKNOWN = "Sender not known"
LONG_START = 600  # a longer first message that no record tells of is a program's brief
_FROM_AGENT = HEADER.split("{", 1)[0]
_COPIED_AT_ONCE = 200

type Place = tuple[int, int]


@dataclass(frozen=True)
class Stretch:
    """The lines of one session after ``after``, up to and with ``until`` (None: no end yet).
    ``name`` is that of the move line drawn above it."""

    leg: int
    session: str
    after: int = 0
    until: int | None = None
    name: str = ""

    def has(self, line: int) -> bool:
        return line > self.after and (self.until is None or line <= self.until)


@dataclass(frozen=True)
class Plan:
    stretches: tuple[Stretch, ...]

    def place(self, name: str) -> Place | None:
        """Where the block of this name stands; None when the chat has no such line."""
        for number, stretch in enumerate(self.stretches):
            if stretch.name and stretch.name == name:
                return number, -1
        parsed = parse_chat_event_id(name)
        if parsed is None:
            return None
        return next(
            (
                (number, parsed[1])
                for number, stretch in enumerate(self.stretches)
                if stretch.leg == parsed[0] and stretch.has(parsed[1])
            ),
            None,
        )


@dataclass(frozen=True)
class Block:
    name: str
    place: Place
    print: str
    html: str
    sends: tuple[str, ...] = ()  # the messages from the deck that this line proves read


@dataclass(frozen=True)
class Part:
    blocks: tuple[Block, ...]
    first: Place  # every line from here to where the part ends has been read
    more: bool
    fork_after: dict[str, int]


def plan(sessions: Sequence[str], moves: object, current: str) -> Plan:
    """The chat's stretches. ``moves`` that are not known, or do not lead to ``current``
    through all the sessions, give today's order: as added, with the current one last."""
    told = _by_moves(sessions, moves, current) if isinstance(moves, tuple) else None
    if told is not None:
        return Plan(told)
    order = [key for key in sessions if key != current]
    order += [current] if current in sessions else []
    return Plan(
        tuple(
            Stretch(sessions.index(key), key, name=f"switch-{sessions.index(key)}" if n else "")
            for n, key in enumerate(order)
        )
    )


def _by_moves(
    sessions: Sequence[str], moves: tuple[Move, ...], current: str
) -> tuple[Stretch, ...] | None:
    if not moves or any(not isinstance(move.target_line, int) for move in moves):
        return None
    arrivals: list[tuple[str, int, str]] = []
    if (source := moves[0].source) is not None:
        # Earlier moves were not saved: what this record does not name comes first, whole.
        named = {source, *(move.target for move in moves)}
        whole = [key for key in sessions if key not in named] + [source]
        arrivals = [(key, 0, f"switch-{sessions.index(key)}") for key in whole if key in sessions]
    at = source
    for move in moves:
        if move.source != at or not isinstance(move.target_line, int):
            return None
        arrivals.append((move.target, move.target_line, f"move-{move.number}"))
        at = move.target
    if at != current or {key for key, _, _ in arrivals} != set(sessions):
        return None
    stretches = []
    for number, (key, after, name) in enumerate(arrivals):
        if not any(other == key for other, _, _ in arrivals[:number]):
            after = 0  # whatever it already had is shown here, or it would be nowhere
        until = next((line for other, line, _ in arrivals[number + 1 :] if other == key), None)
        if until is not None and until < after:
            return None
        stretches.append(Stretch(sessions.index(key), key, after, until, name if number else ""))
    return tuple(stretches)


# Who wrote a line

FORM = FormChange(
    "chat-page-1",
    (
        """CREATE TABLE line_senders (
            message_id TEXT PRIMARY KEY,
            send_id TEXT NOT NULL,
            chat TEXT NOT NULL,
            session TEXT,
            sender TEXT NOT NULL,
            kind TEXT NOT NULL)""",
        "CREATE TABLE line_senders_copied"
        " (one INTEGER PRIMARY KEY CHECK (one = 0), number INTEGER NOT NULL)",
        "INSERT INTO line_senders_copied VALUES (0, 0)",
    ),
)


class Senders:
    """Who sent each message, by the id its line carries. The core forgets a message after 30
    days, so its sender is copied here, whether or not a page is open. Two programs may copy at
    once: the rows and the number reached are one step, which only one of them gets to save."""

    def __init__(self, saver: Saver) -> None:
        self._saver = saver

    def copy(self) -> None:
        """Copy every message handed to an agent since the last time."""
        while True:
            reached = self._saver.read("SELECT number FROM line_senders_copied")[0][0]
            moved, newest = self._saver.moved_since(reached, ("core_send",))
            if not moved:
                return
            batch = moved[:_COPIED_AT_ONCE]
            to = newest if len(batch) == len(moved) else batch[-1].number
            marks = ", ".join("?" * len(batch))
            sends = records.sends(
                self._saver,
                f"provider_id IS NOT NULL AND id IN ({marks})",
                tuple(item.key for item in batch),
            )
            copies = [
                Statement(
                    "INSERT INTO line_senders VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT (message_id) DO UPDATE SET session = excluded.session"
                    " WHERE line_senders.session IS NULL",
                    (send.provider_id, send.id, send.chat, send.session, send.sender, send.kind),
                    ANY_NUMBER,
                )
                for send in sends
            ]
            step = Statement(
                "UPDATE line_senders_copied SET number = ? WHERE number = ?", (to, reached), 1
            )
            try:
                self._saver.save(Step((*copies, step)))
            except NotMatched:
                continue  # the other program was first: go on from where it got

    def of(self, message_ids: Collection[str]) -> dict[str, tuple[str, str]]:
        """The send's id and its sender, by the id in the line."""
        found: dict[str, tuple[str, str]] = {}
        ids = list(message_ids)
        for start in range(0, len(ids), 500):
            some = ids[start : start + 500]
            marks = ", ".join("?" * len(some))
            rows = self._saver.read(
                "SELECT message_id, send_id, sender FROM line_senders"
                f" WHERE message_id IN ({marks})",
                tuple(some),
            )
            found.update({id: (send, sender) for id, send, sender in rows})
        return found

    def deliveries(self, chat: str, texts: Iterable[str]) -> tuple[dict, dict]:
        """Today's delivery records of these words: the deck's own and the person's."""
        deck: dict[str, list[tuple[str, datetime | None]]] = {}
        person: dict[str, list[tuple[str, datetime | None]]] = {}
        wanted = sorted({text for text in texts if text})
        for start in range(0, len(wanted), 200):
            some = wanted[start : start + 200]
            rows = self._saver.read(
                "SELECT message, id, updated_at, hold_reason FROM scheduled_messages"
                " WHERE chat_id = ? AND state IN ('dispatching', 'delivered')"
                f" AND message IN ({', '.join('?' * len(some))})",
                (chat, *some),
            )
            for text, id, at, held in rows:
                own = held is None or held.startswith(SCHEDULED_BATCH_PREFIX)
                try:
                    when = datetime.fromisoformat(str(at))
                except ValueError:
                    when = None
                (deck if own else person).setdefault(text, []).append((id, when))
        return deck, person


@dataclass(frozen=True)
class _Writer:
    words: str
    notice: str | None = None  # the one-line label of a message the deck sent
    sends: tuple[str, ...] = ()
    wrapped: deck_notices.Wrapped | None = None


def _sent_near(sent: Iterable[tuple[str, datetime | None]], at: datetime | None) -> bool:
    """As ``deck_notices.notice_kind`` counts: a person may well write the same words again."""

    def aware(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    return any(
        at is None
        or when is None
        or -deck_notices.DELIVERY_BEFORE <= aware(at) - aware(when) <= deck_notices.DELIVERY_AFTER
        for _, when in sent
    )


def _writer(
    event: TranscriptEvent, first: bool, known: Mapping[str, tuple[str, str]], records_: tuple
) -> _Writer:
    """By what records tell, never by a guess: a line nothing tells of is ``UNKNOWN``."""
    if event.role != "user" or event.subagent or event.notice:
        return _Writer("")
    text = event.text or ""
    message = split_notes(text)[1]
    deck, person = records_
    rows = [known[id] for id in dict.fromkeys(event.message_ids) if id in known]
    sends = tuple(send for send, _ in rows)
    wrapped = None
    # Several messages joined into one line may end in a person's words: those stay in sight.
    if len(set(event.message_ids)) < 2:
        wrapped = deck_notices.unwrap(event.answer or message)
        if wrapped and wrapped.who:
            return _Writer(wrapped.who, None, sends, wrapped)
        if label := deck_notices.machine_label(message):
            return _Writer("", label, sends)
    kind = deck_notices.notice_kind(text, deck, event.ts)
    if rows:
        # The core saves the deck's own messages as a person's; their id tells (#7061).
        senders = {"deck" if deck_notices.sent_kind(send) else sender for send, sender in rows}
        kind = kind or next(filter(None, map(deck_notices.sent_kind, sends)), None)
        if senders == {"deck"}:
            return _Writer("", deck_notices.label(message, kind or "work-release"), sends)
        named = {{"person": YOU, "deck": "the deck"}.get(name, AGENT) for name in senders}
        return _Writer(
            " and ".join(sorted(named, key=lambda name: name != YOU)), None, sends, wrapped
        )
    if kind:
        return _Writer("", deck_notices.label(message, kind))
    if _sent_near(person.get(without_voice_line(without_notes(text)), ()), event.ts):
        return _Writer(YOU, wrapped=wrapped)
    if event.answer:
        return _Writer(YOU)
    if message.startswith(_FROM_AGENT):
        return _Writer("", deck_notices.label(message, "agent-message"))
    if event.by_program:
        return _Writer("")
    if event.typed_outside:
        return _Writer(OUTSIDE)
    if first and not wrapped and len(display_chat_message(message)) > LONG_START:
        return _Writer("", deck_notices.label(message, "start"))
    return _Writer(START if first else UNKNOWN, wrapped=wrapped)


# Reading and drawing


@dataclass(frozen=True)
class _Drawn:
    event: TranscriptEvent
    writer: _Writer
    html: str
    print: str


class Story:
    """One chat's lines. Every read raises ``NotRead`` when it cannot tell."""

    def __init__(
        self,
        senders: Senders,
        templates: Any,
        providers: Mapping[str, Any],
        find: Callable[[str], tuple[Account, Session] | None],
        labels: Callable[[], Mapping[str, str]],
        reasons: Callable[[str], Mapping[str, str]] = lambda session: {},
    ) -> None:
        self._senders = senders
        self._templates = templates
        self._line = templates.get_template("partials/transcript_event.html")
        self._providers = providers
        self._find = find
        self._labels = labels
        self._reasons = reasons
        self._drawn: dict[str, _Drawn] = {}

    def plan(self, chat: Chat, current: str) -> Plan:
        """Without the sessions that this deck can no longer read."""
        whole = plan([item.key for item in chat.sessions], chat.moves, current)
        found = [stretch for stretch in whole.stretches if self._find(stretch.session)]
        return Plan(tuple([replace(item, name="") for item in found[:1]] + found[1:]))

    async def part(
        self, chat: str, told: Plan, before: Place | None = None, shown: Collection[int] = ()
    ) -> Part:
        """The lines just before ``before``, or the newest. ``shown`` are the sessions, by their
        number, that a page shows lines of: one of them that now reads as empty is a failed
        read, since a log does not lose its lines."""
        blocks: list[Block] = []
        fork_after = {}
        number, line = before or (len(told.stretches) - 1, 0)
        cursor = line if before else None
        first: Place = before or (len(told.stretches), 0)
        while number >= 0:
            stretch = told.stretches[number]
            if cursor is None and stretch.until is not None:
                cursor = stretch.until + 1
            at_start = True
            if cursor is None or cursor > stretch.after + 1:
                events, at_start, limit = await self._read(stretch, cursor, stretch.leg in shown)
                fork_after[stretch.session] = max(limit, fork_after.get(stretch.session, 0))
                blocks[:0] = await asyncio.to_thread(self._draw, chat, number, stretch, events)
                if not at_start:
                    first = (number, events[0][0].seq)
                    break
            if stretch.name:
                blocks.insert(0, self._move_line(told, number))
            first = (number, -1)
            number, cursor = number - 1, None
            if len(blocks) >= DETAIL_WINDOW:
                break
        return Part(tuple(blocks), first, first > (0, -1), fork_after)

    async def _read(
        self, stretch: Stretch, before: int | None, shown: bool
    ) -> tuple[list[tuple[TranscriptEvent, bool]], bool, int]:
        """Lines of the stretch, each with whether it is its session's first message, and
        whether they reach the stretch's start."""
        found = self._find(stretch.session)
        if found is None:
            raise NotRead(f"{stretch.session} is not to be found")
        account, session = found
        try:
            detail = await self._providers[account.provider_id].load_transcript(
                account, session, before_seq=before
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise NotRead(str(exc)) from exc
        if shown and not detail.total_events:
            raise NotRead(f"{stretch.session} reads as empty")
        whole = len(detail.events) < DETAIL_WINDOW
        opening = next((item for item in detail.events if item.role == "user"), None)
        lines = [
            (item, whole and item is opening) for item in detail.events if stretch.has(item.seq)
        ]
        # Fewer than asked for, or some from before the stretch: nothing of it is left above.
        return lines, whole or len(lines) < len(detail.events) or not lines, detail.fork_after

    def _draw(
        self,
        chat: str,
        number: int,
        stretch: Stretch,
        events: list[tuple[TranscriptEvent, bool]],
    ) -> list[Block]:
        try:
            ids = {id for event, _ in events for id in event.message_ids}
            known = self._senders.of(ids)
            if ids - known.keys():
                # The core saves a message before its line can be written.
                self._senders.copy()
                known = self._senders.of(ids)
            delivered = self._senders.deliveries(
                chat, deck_notices.candidate_texts(event for event, _ in events)
            )
        except (sqlite3.Error, SaveError) as exc:
            raise NotRead(str(exc)) from exc
        blocks = []
        for event, first in events:
            name = chat_event_id(stretch.leg, event.seq)
            writer = _writer(event, first, known, delivered)
            drawn = self._drawn.get(name)
            if drawn is None or drawn.event != event or drawn.writer != writer:
                html = self._html(stretch, event, name, writer)
                drawn = self._drawn[name] = _Drawn(event, writer, html, _print(html))
            if drawn.html:
                place = (number, event.seq)
                blocks.append(Block(name, place, drawn.print, drawn.html, writer.sends))
        return blocks

    def _html(self, stretch: Stretch, event: TranscriptEvent, name: str, writer: _Writer) -> str:
        notes = split_notes(event.text)[0] if event.role == "user" and event.text else []
        return self._line.render(
            e=event,
            session_key=stretch.session,
            event_id=name,
            observed_message=None,
            deck_label=writer.notice,
            deck_notes=notes if not event.subagent and not event.answer else [],
            wrapped=writer.wrapped,
            written_by=writer.words,
            # Shown on the line; the person's own bubble says enough.
            chat_writing=True,
            named=writer.words != YOU,
        ).strip()

    def _move_line(self, told: Plan, number: int) -> Block:
        leaving, arriving = told.stretches[number - 1 : number + 1]
        source, target = self._find(leaving.session), self._find(arriving.session)
        if source is None or target is None:
            raise NotRead("a session of the chat is not to be found")
        labels = self._labels()
        html = render_leg_switch(
            self._templates,
            LegSwitch(
                to_index=arriving.leg,
                from_account_label=labels.get(source[0].key),
                from_provider_id=source[0].provider_id,
                to_account_label=labels.get(target[0].key),
                to_provider_id=target[0].provider_id,
                reason=self._reasons(arriving.session).get(arriving.session),
            ),
        ).strip()
        return Block(arriving.name, (number, -1), _print(html), html)


def _print(html: str) -> str:
    return hashlib.blake2b(html.encode(), digest_size=6).hexdigest()
