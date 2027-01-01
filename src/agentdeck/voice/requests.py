"""What the owner wants done, from "taken" to its end: said back, held for a moment of quiet,
and sent to the deck chat once in their own words, or they are told that it was not.

A request is an entry on the timeline: settling -> ready -> trying -> sent, refused or lost
(nobody knows whether it arrived). Before "trying" it can still grow or be withdrawn, and any
doubt makes it "asking": only a plain yes to "shall I send it?" makes it ready then. "unsure"
is an attempt that takes too long: they are told, and its end is still waited for. When they
close the talk, one that they heard taken and that nothing puts in doubt goes at once; the deck
chat asks them about any other (#6609). When an update of the deck cuts the talk off, one that
nothing puts in doubt goes on by itself in the next process (#6958)."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, NamedTuple, Protocol

from .parts import SEND_S, History, Line, Part
from .timeline import Entry

log = logging.getLogger(__name__)

QUIET_S = 1.2  # how long a request waits for "no, hold on"
ASKS = 3
UPDATE_S = 10.0  # a talk an update cut off is back in about 2 s; after longer it asks
ASKED_TURNS = 4  # how far back a question may still be what they answer
CONTEXT = 2100  # characters of notes a message carries, under MAX_TALK_CONTEXT
OPEN = ("settling", "asking", "ready")
FLYING = ("trying", "unsure")

SAY_BACK = "Selvä, otan tämän: {words}."
TAKEN = "Selvä."
ASK = "Hoidanko sen?"
ASK_WORDS = "Kuulin pyynnön: {words}. Hoidanko sen?"
ASK_LOST = "Yhteys katkesi kesken pyyntösi: {words}. Hoidanko sen nyt?"
GOES_ON = "Selvä, hoidan sen."
WITHDRAWN = "Selvä, jätetään se."
# They may have asked for something else since, so each names the request it is about (#6527).
NOT_SENT = "Tämä jäi hoitamatta: {words}. Sano se uudestaan, jos haluat sen."
UNSURE = "En tiedä, jäikö tämä minulle: {words}. Tarkista se chatista."
REFUSED = "En saanut pyyntöäsi vastaan."
WHOLE_ANSWER = "Sano vielä kokonaisella lauseella, mitä vastaat."
NEWER_REPLY = "Sain juuri uutta tietoa, joten en ottanut vastaustasi vielä huomioon."

NAMED = (
    'REQUEST {n} is not sent yet: "{words}". Say first, on a line of its own, what the words '
    "below mean for it: >> keep {n} (they leave it as it is), >> change {n}: what they want now, "
    "in English (they add to it or correct it; it then goes with these words added), or "
    ">> withdraw {n} (they do not want it sent). Then answer aloud as usual, but never as if it "
    "were done, ready or on its way. Another matter gets a >> line of its own besides."
)
BARE = (
    "The words below are only a yes or a no and answer no question of the deck chat, so they "
    "cannot be passed on: write no >> line. If something is to be done or decided, ask them to "
    "say in a whole sentence what they want. A yes to your own offer to go through what "
    "waits for them needs no passing on: begin."
)
# With a request still open, "joo" may also be to that one.
BARE_OPEN = (
    "The words below are only a yes or a no, and they had not heard a question of yours to its "
    "end, or were not heard well. They may confirm REQUEST {n} or take it back: then say so on its "
    "line. They decide nothing else: write no other >> line and no >> change, and ask your "
    "question again if it is still open."
)
# The owner, 30 December: removing code is only changing code, so one yes is enough (#6946).
DELETES = (
    "deletes live data, files, accounts or anything else that git cannot bring back (removing "
    "code, or a guide or another file kept in git, is only a change of code)"
)
# The owner, 29 December: a plain yes is enough to what they just heard asked (#6567).
ANSWER = (
    "The words below are only a yes or a no, and they answer your question, heard to its end: "
    '"{question}" If that was your offer to go through what waits for them, begin, with no >> '
    f"line. If a yes to it {DELETES}, costs money or sends a message to anybody else, such "
    "as a reply to a customer, one yes is never enough: unless you had already asked them to "
    "confirm it, ask once more now, naming what happens, with no >> line. If "
    "it does not settle the question, as when you asked which of two, ask again. Else pass it on: "
    "the >> line says in full what they decided."
)
ANSWERED = (
    ' Their yes or no answers this question of the helper, heard to its end: "{question}" If a '
    f"yes to it {DELETES}, costs money or sends a message to another person, and the lines "
    "below do not show that they were asked twice, ask them once more before you do it."
)
# The same when they answer in more words than that, "poistetaan ne, joo": the general rule alone
# let some of these through on one yes (#6951).
AS_ASKED = (
    "Go by what the question says is deleted, never by what might be: starting a Work that "
    "installs, replaces or removes code or an old version of a program needs no second question."
)
NOT_TWICE = (
    "Having them say it again or in a whole sentence, after a yes that did not count, was no "
    "second question."
)
ASKED = (
    'Before the words below you had asked: "{question}" If they are a yes to it, in whatever '
    f"words, and a yes to it {DELETES}, costs money or sends a message to anybody else, one yes "
    "is never enough, however plainly they say it: unless you had already asked them to confirm "
    "it, ask once more now, naming what happens, with no >> line for it, and do not go on to the "
    f"next matter. {NOT_TWICE} {AS_ASKED} Anything else in their words you handle as usual."
)
ASKED_BEFORE = (
    ' Before this they were asked aloud: "{question}" If this is a yes to it, and a yes to '
    f"it {DELETES}, costs money or sends a message to another person, and neither that question "
    "nor the lines below show that they were asked twice, ask them once more before you do it. "
    f"{NOT_TWICE} {AS_ASKED}"
)
HELPER = (
    "The helper read it as: {read}. It has acknowledged this aloud: skip the start note and do "
    "not recap the request. A sentence they have already heard is left out before your reply is "
    "read to them, so let each make sense on its own, and name the topic in a few words if the "
    "talk has moved on. Repeat when asked. To them you and the helper are one: write as I, and "
    "never of a helper."
)
EARLIER = (
    'They answered your earlier reply that begins "{opening}", not anything you wrote after it; '
    "if you pass their answer on, that reply, whole, is answered_reply."
)

CLOSED = (
    " They closed the talk right after this, with no more time to take it back. If it "
    f"{DELETES}, costs money, merges or sends a message to another person, ask them here before "
    "you do it."
)
RESUMED = (
    " An update cut the talk off right after this: a word to take it back may be lost. If it "
    "deletes live data (not code), costs money, merges or sends a message to another person, ask "
    "them here first."
)
# To the quick model. Hearing their own sentence back annoys them (#6958).
ASK_ALOUD = (
    'It is not sure that they want this done: "{words}" (read as: {read}). Ask them now, in one '
    "short question of your own that names the matter in a few words and that a yes or a no "
    'answers, such as "Korjataanko se zoomi?" Do not say their sentence again, answer nothing '
    "and write no >> line."
)
A_QUESTION = re.compile(r"\?\W*$")
# To the deck chat, not as their words (#6609).
UNCONFIRMED = (
    "Not sent: {words}\n\n"
    "(Voice conversation, closed: the owner closed the talk before it was clear that they want the "
    "above, as speech recognition wrote it. It is not a request, an approval or an answer: do "
    "nothing of it. If they have asked for the same since, answer only that it is in hand. Else "
    "tell them in one or two plain sentences, in Finnish, what was left undone, and ask whether "
    "you shall do it. If it is only a yes or a no, or makes no sense, say only that it did not "
    "count, and ask your open question again if there is one.)"
)

YES = frozenset("juu joo jep jees kyllä yes yeah yep yup ok okei".split())
SEND = frozenset("lähetä laita välitä hoida".split())
NEARLY_YES = frozenset("yo jo ja jaa you".split())  # how a short "joo" is misheard
NO = frozenset("ei en no nope".split())
FILLER = frozenset("se sen vaan vain nyt heti sitten eteenpäin pois".split())


def words_of(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def bare(text: str) -> bool:
    """Only a yes or a no: nothing in it says what it answers."""
    words = words_of(text)
    return 0 < len(words) <= 3 and all(word in YES | NO | NEARLY_YES for word in words)


def plain_yes(entry: Entry) -> bool:
    """Only a yes, maybe with "send it now", and heard well."""
    marked = entry.more.get("marked") or entry.text
    said, _, other = marked.partition(" (or: ")
    if "(unsure:" in said:
        return False
    return all(_yes(words_of(text)) for text in (said, other) if text)


def clear(entry: Entry) -> bool:
    """A yes or a no that was heard well, and not as the other of the two as well."""
    marked = entry.more.get("marked") or entry.text
    said, _, other = marked.partition(" (or: ")
    readings = [text for text in (said, other) if text]
    noes = {not NO.isdisjoint(words_of(text)) for text in readings}
    return "(unsure:" not in marked and all(map(bare, readings)) and len(noes) == 1


def _yes(words: list[str]) -> bool:
    if len(words) == 1 and words[0] in NEARLY_YES:
        return True
    known = YES | SEND | FILLER
    return any(word in YES | SEND for word in words) and all(word in known for word in words)


def clip(text: str, size: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= size else text[: size - 1] + "…"


def end_of(text: str, size: int) -> str:
    """The question itself stands last."""
    return text if len(text) <= size else "…" + text[1 - size :]


class Heard(NamedTuple):
    """The deck chat's reply they had heard to its end when they spoke, and what of it."""

    reply: str
    spoken: str
    leg: str
    seq: int
    at: str


class Ports(Protocol):
    async def history(self) -> History: ...
    async def send(
        self,
        send_id: str,
        words: str,
        note: str,
        heard: Heard | None,
        unchanged: Callable[[], bool],
        mine: Callable[[], bool],
    ) -> tuple[str, str]:
        """``sent``, ``refused`` or ``unknown``, and why; however long that takes."""

    async def follow(
        self, send_id: str, text: str, mine: Callable[[], bool]
    ) -> tuple[str, str]: ...

    def record(self, line: dict) -> None: ...


@dataclass(eq=False)
class Request:
    entry: (
        Entry  # ``text``: their words; ``more``: ``id``, ``sent``, ``read``, ``heard``, ``answers``
    )
    lines: list[Line] = field(default_factory=list)  # it is said back in these
    kept: bool = False  # the lines came after it was said back: a cut one is no doubt
    acknowledged: bool = False  # they heard a line that takes it, as it is now, to its end
    since: int = 0  # the quiet is counted from this frame, or from the lines' end
    question: str = ASK_WORDS
    asked: Line | None = None
    asks: int = 0
    version: int = 0
    tries: int = 0
    tried_at: float | None = None
    resumed: bool = False  # it goes on after an update cut the talk off
    carried: list[Entry] = field(default_factory=list)  # the talk's lines that go with it

    @property
    def n(self) -> int:
        return self.entry.n

    @property
    def state(self) -> str:
        return self.entry.state

    @property
    def words(self) -> str:
        return self.entry.text.rstrip(" .!?")

    def heard_taken(self) -> bool:
        said_back = not self.kept and any(line.state == "played" for line in self.lines)
        return self.acknowledged or said_back


def named(text: str, words: str) -> str:
    return text.format(words=clip(words.rstrip(" .!?"), 120))


def left(kept: dict) -> list[str]:
    """What must be told of the requests in the file of a talk that nobody goes on with, with
    what it could not tell itself as it was closed."""
    told = list((kept.get("state") or {}).get("untold") or [])
    for entry in kept["entries"]:
        if entry.get("kind") == "request" and entry.get("state") in ("trying", *OPEN):
            told.append(named(UNSURE if entry["state"] == "trying" else NOT_SENT, entry["text"]))
    return told


class Requests(Part):
    def __init__(self, ports: Ports, pauses: bool = True) -> None:
        self.ports, self.pauses = ports, pauses  # no pause: it goes at once, unasked
        self.all: list[Request] = []  # not at their end, in order
        self.begun: int | None = None  # speech with no words yet, by its first frame
        self.missed = -1  # the last frame at which something may not have been heard
        self.due = False  # they said something that may concern an open request
        self.checking = False
        self.leaving: list[tuple[Request, bool]] = []  # as they closed: whether it stands
        self.phrasing: Request | None = None  # the quick model writes the question about it

    def open(self) -> list[Request]:
        return [request for request in self.all if request.state in OPEN]

    # --- what the talk tells

    def take_up(self) -> None:
        for entry in self.host.timeline.of("request", *OPEN, *FLYING):
            if entry.state in OPEN:
                self.all.append(request := Request(entry, question=ASK_LOST))
                if 0 <= time.time() - entry.more.pop("sure", 0) < UPDATE_S:
                    entry.state, request.resumed = "settling", True
                else:
                    self._doubt(request, ASK_LOST)
            else:
                if entry.state == "trying":
                    self._own(named(UNSURE, entry.text))
                self._end(Request(entry), "lost", "the deck stopped while it was being sent")

    def line_breaks(self, clean: bool) -> None:
        for request in self.open():
            request.version += 1  # a look at the chat that is under way sends nothing any more
            request.entry.more.pop("sure", None)
            if clean and self.begun is None and not self.due and self._plain(request):
                request.entry.more["sure"] = time.time()  # for the next process

    def line_lost(self) -> None:
        self.begun, self.due = None, bool(self.host.timeline.of("heard", "waiting"))
        for request in self.open():
            if request.state != "ready":
                self._doubt(request, ASK_LOST)

    def speech(self, frame: int) -> None:
        self.begun = frame

    def _known(self, frame: int) -> None:
        if self.begun is not None and frame >= self.begun:
            self.begun = None

    def echo(self, frame: int) -> None:
        self._known(frame)
        for request in self.open():
            request.since = self.host.ear.received

    def unheard(self, frame: int, why: str) -> bool:
        self._known(frame)
        self.missed = frame
        if not self.pauses:
            return False
        for request in self.open():
            if request.state == "asking":
                if request.asked is not None and request.asked.state == "played":
                    request.asked = None  # it may have been an answer: asked again
            else:
                whole = all(line.state == "played" for line in request.lines)
                self._doubt(request, ASK if whole else ASK_WORDS)
        return bool(self.open())

    def heard(self, entry: Entry, frame: int) -> bool:
        self._known(frame)
        if not (requests := self.open()):
            return False
        yes = plain_yes(entry)
        asking = next((r for r in requests if r.state == "asking" and r.asked is not None), None)
        if asking is not None and yes:
            if not self._last_said(asking.asked, entry.more["frame"]):
                if asking.asked.state == "played" and entry.more["frame"] >= asking.asked.ended:
                    self.due = True  # to something said after it
                    return False
                if asking.asked.state in ("out", "played", "cut"):
                    asking.asked = None  # begun before they had heard it all: asked again
                return True
            asking.entry.state, asking.version = "ready", asking.version + 1
            asking.acknowledged = True
            self.host.save()
            return True
        said = self.host.timeline.of("said")
        if (
            yes
            and all(r.state != "asking" for r in requests)
            and not (said and "?" in said[-1].text)
        ):
            for request in requests:
                self._keep(request, [])
            return True
        self.due = True
        return False

    def _last_said(self, line: Line, frame: int) -> bool:
        """``line`` had ended before ``frame``, and nothing was said after it."""
        said = self.host.timeline.of("said")
        return line.state == "played" and frame >= line.ended and said[-1] is line.entry

    def tells(self, entries: list[Entry]) -> list[str]:
        if not entries:
            return []
        requests = self.open()
        notes = [NAMED.format(n=r.n, words=clip(r.words, 400)) for r in requests]
        if question := self._answers(entries):
            return [*notes, ANSWER.format(question=end_of(question, 300))]
        if self._says_nothing(entries):
            notes.append(BARE_OPEN.format(n=requests[-1].n) if requests else BARE)
        elif question := self._asked(entries):
            notes.append(ASKED.format(question=end_of(question, 300)))
        return notes

    def written(self, wishes: list[str], entries: list[Entry], lines: list[Line]) -> bool:
        if not entries:
            if (request := self.phrasing) is not None and request.state == "asking":
                if not lines:
                    request.asked = self._ask_fixed(request)
                elif lines[-1].source == f"request:{request.n}":
                    request.asked = lines[-1]
            self.phrasing = None
            return False
        requests, due, self.due = {r.n: r for r in self.open()}, self.due, False
        told: dict[int, tuple[str, str]] = {}
        new: list[str] = []
        for wish in wishes:
            found = re.match(r"(keep|change|withdraw)\s+#?(\d+)\b[\s:.,-]*(.*)", wish, re.I | re.S)
            if found is None:
                new.append(wish)
            elif int(found[2]) in requests:
                told[int(found[2])] = (found[1].lower(), found[3])
            elif found[1].lower() != "keep":  # it had left already: that is a matter of its own
                new.append(f"{found[1]} the request before this: {found[3]}".strip(" :"))
        words = " ".join(entry.text for entry in entries)
        for n, request in requests.items():
            verb, reading = told.get(n, ("", ""))
            if not verb and new and n == max(requests):
                # Said while it waited, and not told apart from it: nothing is lost in one message.
                verb, reading, new = "change", "; ".join(new), []
            if verb == "withdraw":
                self._drop(request, "they took it back", None if lines else WITHDRAWN)
            elif verb == "change" and self._says_nothing(entries):
                self._refuse(words)
                yes = all(clear(e) and NO.isdisjoint(words_of(e.text)) for e in entries)
                if yes and request.state != "asking":
                    self._keep(request, lines)
                    self._own(WHOLE_ANSWER)
                else:  # it may have been a no to this one
                    self._doubt(request, request.question)
            elif verb == "change":
                self._grow(request, entries, reading or words, lines)
            elif verb == "keep" and request.state != "asking":
                self._keep(request, lines)
            elif verb or due:
                self._doubt(request, request.question)
        if new:
            self._take("; ".join(new), entries, lines)
        return bool(wishes)

    def stopped(self, lines: list[Line], by_them: bool) -> None:
        if by_them:
            return  # what they said tells what becomes of it
        for request in self.open():
            if request.state == "settling" and any(line in request.lines for line in lines):
                self._doubt(request, ASK_WORDS)

    def rests(self) -> None:
        self.begun, self.due = None, False
        for request in self.open():
            if request.state == "asking":
                self._drop(request, "they did not say yes to sending it", NOT_SENT)

    def holds(self) -> bool:
        return any(
            request.state == "settling"
            or request.state == "asking"
            and (request.asked is None or request.asked.state != "played")
            for request in self.open()
        )

    def closing(self, by_them: bool = False) -> str:
        told = []
        if by_them:
            self.leaving = [(request, self._stands(request)) for request in self.open()]
        for request in list(self.all):
            if request.state == "trying":
                told.append(named(UNSURE, request.words))
            elif request.state in OPEN and by_them:
                continue  # open in the file until ``leave`` has sent it
            elif request.state in OPEN:
                told.append(named(NOT_SENT, request.words))
                self._end(request, "withdrawn", "the talk ended")
                continue
            self._end(request, "lost", "the talk ended before its answer came")
        return " ".join(dict.fromkeys(told))

    def _stands(self, request: Request) -> bool:
        """Whether they surely want it, as they close the talk before it went."""
        return not self.pauses or (
            self._plain(request)
            and self.begun is None
            and not self.due
            and self.host.ear.quiet(request.since) is not None
            and request.heard_taken()
        )

    @staticmethod
    def _plain(request: Request) -> bool:
        """Nothing in the request itself is in doubt."""
        unsure = "[unsure:" in request.entry.more["sent"]
        return request.state != "asking" and not unsure and not bare(request.words)

    async def leave(self) -> None:
        """What the next talk must tell them is in the file's ``untold``."""
        mine = self.host.timeline.mine
        for request, stands in self.leaving:
            entry, state = request.entry, "refused"
            note = CLOSED
            if heard := entry.more["heard"]:  # there is no time to see if it still stands
                note += " " + EARLIER.format(opening=clip(Heard(*heard).reply, 160))
            try:
                if not stands:
                    text = UNCONFIRMED.format(words=entry.more["sent"])
                    state, _ = await self.ports.follow(f"voice-{uuid.uuid4().hex}", text, mine)
                elif (note := self._put(request, note)) is not None:
                    state, _ = await self.ports.send(
                        entry.more["id"], entry.more["sent"], note, None, lambda: False, mine
                    )
            except Exception:
                log.exception("voice: a request's fate is unknown")
                state = "unknown"
            if stands and state == "sent":
                entry.state, entry.more["at"] = "sent", self.host.timeline.now()
                self.all.remove(request)
            else:
                unsure = stands and state == "unknown"
                if state != "sent":
                    text = named(UNSURE if unsure else NOT_SENT, request.words)
                    self.host.timeline.state["untold"].append(text)
                self._end(request, "lost" if unsure else "withdrawn", "the talk ended")
            self.host.save()

    # --- what becomes of one

    def _take(self, read: str, entries: list[Entry], lines: list[Line]) -> None:
        words = " ".join(entry.text for entry in entries)
        if self._says_nothing(entries):
            self._refuse(words)
            self._own(WHOLE_ANSWER)
            return
        entry = self.host.timeline.add("request", words, "settling")
        entry.more = {
            "id": f"voice-{uuid.uuid4().hex}",
            "sent": " ".join(e.more.get("sent") or e.text for e in entries),
            "owners": [e.n for e in entries],
            "read": read,
            "heard": self._heard_reply(entries),
            "answers": self._answers(entries),
            "asked": self._asked(entries),
        }
        self.all.append(request := Request(entry))
        self._say_back(request, lines)
        if self.pauses and self.missed > entries[-1].more["frame"]:
            self._doubt(request, ASK_WORDS)

    def _says_nothing(self, entries: list[Entry]) -> bool:
        """Only a yes or a no, to no question they had heard to its end: never sent as an answer."""
        return (
            bare(" ".join(entry.text for entry in entries))
            and self._heard_reply(entries) is None
            and not self._answers(entries)
        )

    def _refuse(self, words: str) -> None:
        self.host.note(f"NOT passed on to the deck chat: {words}. It answers nothing.")

    def _say_back(self, request: Request, lines: list[Line]) -> None:
        request.version += 1
        request.kept = request.acknowledged = False
        request.asked, request.since = None, self.host.ear.received
        request.lines = list(lines)
        if not lines:
            text = SAY_BACK.format(words=request.words) if self.pauses else TAKEN
            line = self.host.say(text, f"request:{request.n}")
            request.lines = [line] if line is not None else []

    def _grow(self, request: Request, entries: list[Entry], read: str, lines: list[Line]) -> None:
        entry = request.entry
        entry.text = f"{entry.text} {' '.join(e.text for e in entries)}"
        entry.more["sent"] += " " + " ".join(e.more.get("sent") or e.text for e in entries)
        entry.more.setdefault("owners", []).extend(e.n for e in entries)
        entry.more["read"] += f"; then: {read}"
        entry.more["answers"] = self._answers(entries) or entry.more.get("answers", "")
        entry.more["asked"] = self._asked(entries) or entry.more.get("asked", "")
        entry.state = "settling"
        self._say_back(request, lines)

    def _keep(self, request: Request, lines: list[Line]) -> None:
        """As it is; the quiet begins again."""
        request.acknowledged = request.heard_taken()
        request.entry.state, request.kept = "settling", True
        request.version += 1
        request.lines, request.since = list(lines), self.host.ear.received

    def _doubt(self, request: Request, question: str) -> None:
        if request.state != "asking":
            request.entry.state, request.question = "asking", question
        request.version += 1
        request.asked = None

    def _drop(self, request: Request, why: str, tell: str | None = NOT_SENT) -> None:
        self.host.note(f"NOT passed on to the deck chat: {request.words}. Why: {why}.")
        self.host.page(type="status", text="not_sent")
        self._end(request, "withdrawn", why)
        if tell:
            self._own(named(tell, request.words))

    def _end(self, request: Request, state: str, why: str) -> None:
        request.entry.state = state
        if request in self.all:
            self.all.remove(request)
        more = {"dropped": request.entry.text, "why": why}
        self.ports.record({"id": request.entry.more["id"], **more})

    def _own(self, text: str) -> None:
        self.host.say(text, "own")

    # --- time

    def tick(self, now: float, calm: bool) -> None:
        requests = self.open()
        if self.begun is None and not self.due:
            for request in requests:
                if request.state == "settling":
                    self._settled(request, calm)
            asking = next((r for r in requests if r.state == "asking"), None)
            # A question now would cut a line that has just been given to say.
            told = all(line.state in ("played", "cut") for r in requests for line in r.lines)
            if asking is not None and calm and told:
                self._ask(asking)
        flying = next((r for r in self.all if r.state in FLYING), None)
        if flying is not None:
            if flying.tried_at is None:
                flying.tried_at = now
            elif flying.state == "trying" and now - flying.tried_at > SEND_S:
                flying.entry.state = "unsure"
                self._tell_unsure(flying)
                self.host.save()
        elif requests and requests[0].state == "ready" and not self.checking:
            if self.begun is None and not self.due:
                request = requests[0]
                if not request.entry.more["heard"]:
                    self._attempt(request, None, "", lambda: False)
                    return
                self.checking, version = True, request.version
                self.host.work(
                    self.ports.history(), lambda found: self._checked(request, version, found)
                )

    def _settled(self, request: Request, calm: bool) -> None:
        if self.pauses:
            if request.resumed and not request.lines and not request.acknowledged:
                # What took it was cut, and a "no" may have been: they hear that it goes.
                if calm and (line := self.host.say(GOES_ON, f"request:{request.n}")):
                    for other in self.open():  # said once for all of them
                        if other.resumed and other.state == "settling" and not other.lines:
                            other.lines, other.kept = [line], False
                return
            if not request.kept and any(line.state == "cut" for line in request.lines):
                self._doubt(request, ASK_WORDS)
                return
            if any(line.state not in ("played", "cut") for line in request.lines):
                return
            since = max([request.since, *(line.ended or 0 for line in request.lines)])
            if (self.host.ear.quiet(since) or 0) < QUIET_S:
                return
        request.entry.state = "ready"

    def _ask(self, request: Request) -> None:
        asked = request.asked
        if asked is not None and asked.state != "cut":
            if asked.state != "played" or self._last_said(asked, asked.ended):
                return
        if request.asks >= ASKS:
            self._drop(request, "they did not answer whether to send it")
            return
        request.asks += 1
        if "{words}" not in request.question:
            request.asked = self._ask_fixed(request)
            return
        self.phrasing, request.asked = request, None
        read = clip(request.entry.more["read"], 300)
        note = ASK_ALOUD.format(words=clip(request.words, 400), read=read)
        self.host.ask(note, f"request:{request.n}", A_QUESTION)

    def _ask_fixed(self, request: Request) -> Line | None:
        text = request.question.format(words=request.words)
        return self.host.say(text, f"request:{request.n}")

    # --- sending

    def _heard_reply(self, entries: list[Entry]) -> Heard | None:
        """The deck chat's reply that all these words answer: read to its end before they
        began, with nothing said after it."""
        found = None
        for entry in entries:
            said = [e for e in self.host.timeline.of("said") if e.n < entry.n]
            source = said[-1].more.get("source", "") if said else ""
            replies = {f"reply:{e.n}": e for e in self.host.timeline.of("reply", "read")}
            reply = replies.get(source)
            ended = said[-1].more.get("ended") if said else None
            if reply is None or ended is None or ended > entry.more["frame"]:
                return None
            if not reply.more["whole"] or found not in (None, reply):
                return None
            found = reply
        more = found.more if found is not None else {}
        return Heard(*(more[name] for name in Heard._fields)) if more else None

    def _answers(self, entries: list[Entry]) -> str:
        """The quick model's own question that these words, only a yes or a no, answer: heard to
        its end before they began, with nothing said after it. With what it said before it, or
        nobody could tell what "shall it be closed?" is about."""
        if not self.pauses or not all(clear(entry) for entry in entries):
            return ""
        talk = [e for e in self.host.timeline.entries if e.kind in ("heard", "said")]
        said = [e for e in talk if e.kind == "said" and e.n < entries[-1].n]
        if not said or said[-1].n > entries[0].n:
            return ""
        if not said[-1].more.get("source", "").startswith("answer:"):
            return ""  # the deck chat's, or the talk's own
        last, ended = said[-1], said[-1].more.get("ended")
        if last.state != "played" or ended is None or ended > entries[0].more["frame"]:
            return ""
        if not last.text.rstrip().endswith("?"):
            return ""
        spoken: list[str] = []
        for entry in reversed(talk[: talk.index(last) + 1]):
            if entry.kind == "heard":
                break
            spoken.insert(0, entry.text)
        return " ".join(spoken)

    def _asked(self, entries: list[Entry]) -> str:
        """The last question they were asked before these words, by the quick model or the deck
        chat, heard to its end or spoken over. Lines that ask nothing do not hide it, such as
        "say it in a whole sentence" after a bare yes, or an answer to "which ones?". The words
        may be about something else."""
        if not self.pauses or self._answers(entries):
            return ""  # ``ANSWER`` says it of the bare ones
        turns = [""]  # what was said to them between their words, the newest first
        for entry in reversed(self.host.timeline.entries):
            if entry.n > entries[-1].n:
                continue
            if entry.kind == "said":
                turns[-1] = f"{entry.text} {turns[-1]}".strip()
            elif entry.kind == "heard" and turns[-1]:
                turns.append("")
        return next((text for text in turns[:ASKED_TURNS] if "?" in text), "")

    def _checked(self, request: Request, version: int, found: Any) -> None:
        self.checking = False
        if request.version != version or request.state != "ready":
            return
        if self.begun is not None or self.due:
            return  # somebody speaks: looked at again once it is known what they said
        history = found if isinstance(found, History) else None
        more = request.entry.more
        heard, note = Heard(*more["heard"]), ""
        if history is not None and not history.unchanged() and request.tries < ASKS:
            request.tries += 1  # a chat at work writes while it is read
            return
        stands = history is not None and history.unchanged()
        replies = history.replies if stands and history.leg == heard.leg else ()
        at = next((n for n, r in enumerate(replies) if r.seq == heard.seq), None)
        if at is None or replies[at].text != heard.reply:
            heard = None
            if bare(request.words):
                why = "the question has changed" if stands else "the deck chat cannot be read"
                self._drop(request, why, NEWER_REPLY if stands else NOT_SENT)
                return
        elif at + 1 < len(replies) or not history.newest_is_reply:
            note = " " + EARLIER.format(opening=clip(heard.reply, 160))
        self._attempt(request, heard, note, history.unchanged if history else lambda: False)

    def _attempt(
        self, request: Request, heard: Heard | None, note: str, unchanged: Callable[[], bool]
    ) -> None:
        entry = request.entry
        if request.resumed:
            note += RESUMED
        if (note := self._put(request, note)) is None:
            if not self.host.timeline.taken:
                self._drop(request, "the talk's file cannot be written")
            return
        self.host.work(
            self.ports.send(
                entry.more["id"],
                entry.more["sent"],
                note,
                heard,
                unchanged,
                self.host.timeline.mine,
            ),
            lambda result: self._answered(request, result),
        )

    def _put(self, request: Request, note: str) -> str | None:
        """On disk as tried first: after a crash it is told as unsure and never sent again. The
        whole note that goes with it; None when that could not be written."""
        host, entry = self.host, request.entry
        note = HELPER.format(read=clip(entry.more["read"], 300)) + note
        if question := entry.more.get("answers"):
            note += ANSWERED.format(question=end_of(question, 300))
        if asked := entry.more.get("asked"):
            note += ASKED_BEFORE.format(question=end_of(asked, 300))
        if host.early_discussion:
            entry.more["reference"] = f"[Request reference {entry.more['id']}]"
            note += " " + entry.more["reference"]
        lines, room = [], CONTEXT - len(note)
        for line in reversed(host.timeline.unsent(context=host.early_discussion)):
            room -= len(host.line(line)) + 3
            if room < 0:
                break
            lines.insert(0, line)
        # A refusal of an overlapping discussion cannot release the request's own words.
        for line in host.timeline.of("heard"):
            if line.n in entry.more.get("owners", ()):
                line.more["requested"] = entry.n
        request.carried = lines
        for line in lines:
            line.more["went"] = entry.n
        entry.state, entry.more["upto"] = "trying", host.timeline.position
        request.tried_at = None
        if not host.save():
            self._give_back(request)
            return None
        if lines:
            told = " / ".join(host.line(line) for line in lines)
            note = f"{note} The conversation's last lines: {told}"
        return note

    def _give_back(self, request: Request) -> None:
        for line in self.host.timeline.of("heard"):
            if line.more.get("requested") == request.n:
                del line.more["requested"]
        for line in request.carried:
            line.more.pop("went", None)

    def _tell_unsure(self, request: Request) -> None:
        self.host.note(f"It is not known whether this reached the deck chat: {request.words}")
        self._own(named(UNSURE, request.words))

    def _answered(self, request: Request, result: Any) -> None:
        """The attempt has ended: the port records it, also when this talk has not lived to."""
        state, why = result if isinstance(result, tuple) else ("unknown", repr(result))
        entry = request.entry
        if state == "sent":
            entry.state = "sent"
            entry.more["at"] = self.host.timeline.now()
            self.all.remove(request)
            self.host.note(f"Passed on to the deck chat in their words: {request.words}")
            self.host.page(type="status", text="sent")
        elif state == "refused":
            self._give_back(request)
            self._drop(request, f"the deck chat refused it: {why}", REFUSED)
            entry.state = "refused"
        else:
            if entry.state != "unsure":
                self._tell_unsure(request)
            self._end(request, "lost", why)
        self.host.save()
