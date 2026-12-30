"""Sound to phrases: when somebody speaks, when a phrase is over, when it is quiet enough to
rest, and what a phrase's words were.

Everything is counted in frames of sound that came and were judged, never on a clock: a
microphone that stalls is not quiet. ``frame`` in an event is the first frame of its speech."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from difflib import SequenceMatcher

RATE = 16000
FRAME_BYTES = 1024  # 32 ms of 16-bit sound, what the detector judges at a time
FRAME_S = FRAME_BYTES / 2 / RATE


def frames(seconds: float) -> int:
    return round(seconds / FRAME_S)


START = 4  # frames of speech in a row that begin a phrase
CUT = 12  # and this many over the voice stop it: 0.4 s
PAUSE = 13  # quiet that ends a phrase: 0.4 s, and never less
LONGEST = frames(27)  # the speech service takes no more
BEFORE = frames(0.5)  # sound from before the first frame that goes with a phrase
NAME_BEFORE = frames(1.3)  # its name's detector needs more
NAME_EVERY = frames(0.6)  # of speech: how often its name is looked for in a phrase going on
NAME_WINDOW = frames(2)  # and in how much of its end
QUIET_S = 8.0
# Speech that begins this soon after it fell asleep is still said to it. On 28-29 Dec 2026 it
# began 0.2 to 1.4 seconds after in 4 of 97 sleeps, and the next at 2.9 (#6587).
STILL_S = 2.0
ROOM = frames(2)  # speech that goes on this long past the eight seconds is looked at
LATE_S = 1.0
LOST_TICKS = 8


@dataclass(frozen=True)
class Began:
    frame: int
    over: bool  # the voice was speaking


@dataclass(frozen=True)
class CutIn:
    """They have spoken over the voice for long enough to mean it."""


@dataclass(frozen=True)
class Missed:
    """Something was said over the voice, which is not to be interrupted: not heard."""

    frame: int


@dataclass(frozen=True)
class Phrase:
    pcm: bytes
    frame: int
    blip: bool  # a short sound over the voice: a cough, or the voice's own echo
    spoken: int = 0  # frames of speech in it
    still: bool = False  # it began just after the ear fell asleep


@dataclass(frozen=True)
class GoesOn:
    """Resting, somebody is still speaking: its name may be in the newest of it."""

    pcm: bytes
    frame: int
    spoken: int


@dataclass(frozen=True)
class Unclear:
    """Speech goes on though it should rest: a television, unless there are words in it."""

    pcm: bytes


@dataclass(frozen=True)
class Gap:
    """Sound is missing. ``speaking``: in the middle of a phrase."""

    why: str
    speaking: bool


@dataclass(frozen=True)
class Rest:
    why: str
    quiet: bool = False  # nobody spoke: what they say in the next moment is still for it


Event = Began | CutIn | Missed | Phrase | GoesOn | Unclear | Gap | Rest


class Ear:
    def __init__(self, resting: bool = False, early: bool = False) -> None:
        self.resting = resting
        self.early = early  # whether its name is looked for before a phrase is over
        self.interrupts = True  # whether speech over the voice stops it
        self.waiting: deque[bytes] = deque()  # sound the detector has not judged
        self.part = b""  # less than a frame
        self.owed = 0  # answers still to come for sound that was thrown away
        self.received = self.done = 0
        self.before: deque[bytes] = deque(maxlen=NAME_BEFORE)
        self.hearing: set[int] = set()  # phrases whose words are not back, by first frame
        self.hole = -1  # the frame at which sound was last missing
        self.stirred, self.stirred_at = 0, 0.0  # when it was last talked to, or talked
        self.sound_s, self.ahead, self.sound_at = 0.0, None, 0.0
        self.late = 0
        self.looked: int | None = None
        self.slept: tuple[int, float] | None = None  # the frame and time it fell asleep in quiet
        self._forget()

    def _forget(self) -> None:
        self.speaking = self.over = self.told = self.still = False
        self.first = self.loud = self.spoken = self.silent = 0
        self.phrase: list[bytes] = []
        self.before.clear()

    # --- sound in

    def sound(self, pcm: bytes, now: float) -> None:
        self.sound_at = now
        self.sound_s += len(pcm) / 2 / RATE
        ahead = now - self.sound_s
        self.ahead = ahead if self.ahead is None else min(self.ahead, ahead)
        data = self.part + pcm
        whole = len(data) // FRAME_BYTES * FRAME_BYTES
        self.part = data[whole:]
        self.waiting.extend(data[at : at + FRAME_BYTES] for at in range(0, whole, FRAME_BYTES))
        self.received += whole // FRAME_BYTES

    def judged(self, chance: float, over: bool) -> list[Event]:
        """The detector's chance of speech in the next frame; ``over``: the voice speaks."""
        if self.owed:
            self.owed -= 1
            return []
        if not self.waiting:
            return []
        chunk = self.waiting.popleft()
        self.done += 1
        if self.speaking:
            return self._goes_on(chunk, chance, over)
        self.before.append(chunk)
        if chance <= (0.7 if over else 0.5):
            self.loud, self.told = 0, False
            return []
        self.loud += 1
        if self.loud == 1:
            self.first = self.done
        if self.loud < START:
            return []
        if over and not self.interrupts:
            missed, self.told = not self.told, True
            return [Missed(self.first)] if missed else []
        self.speaking, self.over, self.told = True, over, False
        self.still = self._still()
        self.spoken, self.silent = self.loud, 0
        self.phrase = list(self.before)[-(NAME_BEFORE if self.resting else BEFORE) :]
        self.before.clear()
        return [Began(self.first, over)]

    def _still(self) -> bool:
        """By the clock too: asleep, the page sends only what is louder than the room, so an
        hour may be a second of sound."""
        if not self.resting or self.slept is None:
            return False
        frame, at = self.slept
        return self.first <= frame + frames(STILL_S) and self.sound_at - at <= STILL_S + LATE_S

    def dozes(self, now: float) -> bool:
        """Whether speech that begins now may still be for it, though it has fallen asleep."""
        return self.resting and self.slept is not None and now - self.slept[1] < STILL_S + LATE_S

    def _goes_on(self, chunk: bytes, chance: float, over: bool) -> list[Event]:
        self.phrase.append(chunk)
        self.silent = 0 if chance > 0.35 else self.silent + 1
        self.spoken += not self.silent
        events: list[Event] = []
        if over and self.interrupts and self.spoken >= CUT and not self.told:
            self.told = True
            events.append(CutIn())
        if self.silent >= PAUSE or len(self.phrase) >= LONGEST:
            blip = self.over and self.spoken < CUT
            pcm = b"".join(self.phrase)
            events.append(Phrase(pcm, self.first, blip, self.spoken, self.still))
            self.hearing.add(self.first)
            self._forget()
        elif self.early and self.resting and not self.silent and not self.spoken % NAME_EVERY:
            newest = b"".join(self.phrase[-NAME_WINDOW:])
            events.append(GoesOn(newest, self.first, self.spoken))
        return events

    def heard(self, frame: int) -> None:
        """What was said in the phrase that began at ``frame`` is known, or given up."""
        self.hearing.discard(frame)

    # --- quiet and gaps

    def quiet(self, since: int) -> float | None:
        """Seconds of sound after frame ``since`` that was judged and had no speech in it.
        None when that is not known: sound was missing, somebody is speaking, or the words of
        a phrase are still being written. It only grows as sound comes in."""
        if self.hole >= since or self.speaking or self.loud or self.hearing:
            return None
        return max(0, self.done - since) * FRAME_S

    def stir(self, now: float) -> None:
        """It was talked to, or it talked: its eight seconds begin again."""
        self.stirred, self.stirred_at = self.received, now

    def tick(self, now: float, idle: bool) -> list[Event]:
        """Called a few times a second; ``idle``: nothing is being said or thought about."""
        late = (
            not self.resting and self.ahead is not None and now - self.sound_s - self.ahead > LATE_S
        )
        # Counted in ticks: a process that itself stood still has not waited for anything.
        self.late = self.late + 1 if late else 0
        if self.late >= LOST_TICKS:
            return [self.gap("the microphone's sound stopped")]
        if self.resting or not idle:
            return []
        if now - max(self.sound_at, self.stirred_at) > QUIET_S:
            return [Rest("no sound comes from the microphone")]
        end = self.stirred + frames(QUIET_S)
        if self.done < end or any(frame < end for frame in self.hearing):
            return []
        if not self.speaking:
            return [] if self.loud else [Rest("eight quiet seconds", quiet=True)]
        if self.first >= end and self.done >= end + ROOM and self.looked != self.first:
            self.looked = self.first
            return [Unclear(b"".join(self.phrase))]
        return []

    def gap(self, why: str) -> Gap:
        """Sound is missing: what comes after it is no part of what was before."""
        spoke = self.speaking and not self.resting
        self.owed += len(self.waiting)
        self.waiting.clear()
        self.done = self.hole = self.received
        self.late, self.ahead, self.slept = 0, None, None
        self._forget()
        return Gap(why, spoke)

    def new_detector(self) -> None:
        self.gap("")
        self.owed, self.part = 0, b""

    # --- resting

    def rest(self, now: float | None = None) -> None:
        """``now``: speech that begins in the next moment is still said to it."""
        self.resting = True
        self.slept = None if now is None else (self.received, now)
        self.hearing.clear()
        before = list(self.before)  # its name may come at once, and needs the quiet before it
        self._forget()
        self.before.extend(before)

    def wake(self, now: float, named: bool) -> None:
        """``named``: by its name, so what is being said goes on to it. After a tap what the
        room was saying is not for it."""
        self.resting = False
        self.ahead = None  # resting, the page sends only what is louder than the room
        if not named:
            self.hearing.clear()
            self._forget()
        self.stir(now)


# --- words

YES = frozenset("joo juu jep jees kyllä yes yeah ok okei".split())
NO = frozenset("ei en eikä älä no nope".split())
#: What speech recognition writes for a short "joo".
NEARLY_YES = frozenset("yo ja jaa jo".split())


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


@dataclass(frozen=True)
class Words:
    plain: str = ""
    marked: str = ""  # for the quick model: badly heard parts are named
    sent: str = ""  # and for the deck chat
    other_voice: bool = False
    #: Seconds of it. Under a second of the owner's own can be taken for another's
    #: (``WHOLE_MIN_S`` in ``scripts/speech_server.py``).
    other_s: float = 0.0


def read_words(reply: dict, name: re.Pattern | None = None) -> Words | None:
    """The speech service's answer. With ``name``, only what follows it, and None when the
    name is not in the words."""
    parts = [
        (part["text"].strip(), part.get("unsure") is True)
        for part in reply.get("segments") or []
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    parts = [part for part in parts if part[0]] or [(str(reply.get("text") or "").strip(), False)]
    # A short phrase is written by two engines.
    second = str(reply.get("whisper") or "").strip()
    if name is not None:
        found = name.search(" ".join(text for text, _ in parts))
        other = name.search(second)
        second = second[other.end() :].strip(" ,.!?:;-") if other else ""
        if found is None and other is None:
            return None
        parts = _after(parts, found.end()) if found else [(second, False)]
    plain = " ".join(text for text, _ in parts).strip()
    marked = " ".join(f"(unsure: {text})" if unsure else text for text, unsure in parts).strip()
    if plain and second and words(second) != words(plain):
        marked += f" (or: {second})"
    sent = " ".join(f"[unsure: {text}]" if unsure else text for text, unsure in parts).strip()
    others = [] if plain else reply.get("dropped_voice") or []
    other_s = sum(one["end"] - one["start"] for one in others)
    return Words(plain, marked, sent, bool(others), other_s)


def _after(parts: list[tuple[str, bool]], end: int) -> list[tuple[str, bool]]:
    left = []
    for text, unsure in parts:
        rest = text[max(end, 0) :].lstrip(" ,.!?:;-") if end > 0 else text
        end -= len(text) + 1
        if rest:
            left.append((rest, unsure))
    return left


def is_echo(plain: str, said: Iterable[str], blip: bool = False) -> bool:
    """The voice heard back through the microphone: words it just said, in their order. A yes
    or a no that was not among them is always a person's. ``blip``: a short sound over the
    voice, of which one word is enough."""
    heard, spoken = words(plain), [word for line in said for word in words(line)]
    answers = (YES | NO | NEARLY_YES).intersection(heard)
    if len(heard) < 3:
        return blip and bool(heard) and not answers and set(heard) <= set(spoken)
    size = len(heard) + 2  # recognition may miss a word or two
    for at in range(max(1, len(spoken) - size + 1)):
        window = spoken[at : at + size]
        if answers <= set(window):
            blocks = SequenceMatcher(None, window, heard, autojunk=False).get_matching_blocks()
            if sum(block.size for block in blocks) >= 0.85 * len(heard):
                return True
    return False
