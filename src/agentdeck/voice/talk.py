"""One talk: the only place where hearing, saying and thinking meet.

Everything that happens is an event in one queue, handled one at a time by an ``_on_...``
method that never waits. Slow work (speech recognition, making sound, the quick model) runs
outside and comes back as an event that names what it was for; when something has made that
stale, it is dropped. So "nobody spoke" and "somebody spoke" cannot cross, with no lock."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple, Protocol

from . import ear as hearing
from .ear import Ear, is_echo, read_words
from .mind import Ask, Mind, MindFailed, Sentence, Wish
from .mouth import Line, Mouth
from .parts import Part
from .places import CORRECT, GREET, NUDGE, Place
from .timeline import Entry, Timeline, told

log = logging.getLogger(__name__)

TICK_S = 0.25
CALM_S = 1.2
NUDGE_S = 2.5
UNANSWERED = "Viimeksi sanomasi jäi käsittelemättä. Sano se uudestaan, jos se on tärkeä."
BROKE = (
    "Your answer to these words broke off after: {written} Nothing came of it. Answer them "
    "again, whole, with its >> line if they want something done."
)
KEEP_S = 60.0  # a talk whose page is gone stays this long
MIND_KEPT_S = 600.0  # the quick model's process is let go after resting this long
ASKED_S = 60.0  # a sound without words is no answer to a question older than this
FACTS_S, RESTING_FACTS_S = 30.0, 300.0
RETRY_S = 0.5
FAILURES = 3
LAST_WORDS_S = 5.0
LEAVE_S = 10.0  # a talk they closed stays this long to send what it had taken
OTHER_S = 1.0  # another voice this long is not a "no" of theirs that was misjudged
OTHER_LEFT_S = 0.5  # and so much of the sound may be anything else
LINES_TOLD = 20
NAME_FRAMES = hearing.frames(4)  # resting, speech this short may be its name
AFTER_NAME = hearing.frames(0.25)  # less speech than this after its name says nothing


class SpeechFailed(Exception):
    """The speech service did not do what it was asked."""


class Facts(NamedTuple):
    lines: tuple[str, ...] = ()
    known: frozenset[str] = frozenset()  # the sources that answered
    rows: frozenset[tuple[str, str]] = frozenset()  # what an answer may rest on


class Detector(Protocol):
    def write(self, pcm: bytes) -> None: ...
    def __aiter__(self) -> AsyncIterable[list[float]]: ...
    def close(self) -> None: ...


class Ports(Protocol):
    """What a talk needs from outside. Each raises ``SpeechFailed`` when it could not."""

    async def open_detector(self) -> Detector: ...
    async def hear(self, pcm: bytes) -> dict: ...
    async def called(self, pcm: bytes) -> tuple[bool, bool]:
        """Whether its name is in the sound, and whether speech goes on after it."""

    async def say(self, text: str) -> bytes: ...
    async def facts(self) -> Facts: ...
    def record(self, line: dict) -> None: ...
    def closed(self, talk: Talk) -> None: ...


@dataclass(eq=False)
class Sound:
    """A phrase on its way to words. No ``entry``: it may only be the talk's name."""

    pcm: bytes
    frame: int
    entry: Entry | None = None
    named: bool = False
    blip: bool = False  # short, and over the voice
    spoken: int = 0  # frames of speech in it
    still: bool = False  # begun just after it fell asleep: words in it wake it
    joined: list[Entry] = field(default_factory=list)


@dataclass(eq=False)
class Answer:
    entry: Entry  # the "ask" on the timeline: its number names this answer
    asked: list[Entry]
    asked_text: list[str]  # their words as it was asked
    note: str
    notes: list[str]
    started: float
    name: str = ""  # of its lines, when a part gave one
    only: re.Pattern | None = None  # a sentence that is not so is not said
    written: list[str] = field(default_factory=list)
    wishes: list[str] = field(default_factory=list)
    done: bool = False  # written to its end; it may still be being said
    taken: bool = False  # and what it says they want is in a part's hands

    @property
    def source(self) -> str:
        return self.name or f"answer:{self.entry.n}"


class Talk:
    def __init__(
        self,
        place: Place,
        ports: Ports,
        timeline: Timeline,
        mind: Mind,
        parts: Iterable[Part] = (),
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.place, self.ports, self.timeline, self.mind = place, ports, timeline, mind
        self.early_discussion = place.checked
        self.parts = list(parts)
        for part in self.parts:
            part.host = self
        self.chat: str = timeline.state.get("chat") or ""
        self.now = now
        self.events: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self.tasks: set[asyncio.Task] = set()
        self.over = asyncio.Event()
        self.closed = self.falling = self.stopped = False
        self.send: Callable[[dict], None] | None = None  # the page on the line
        self.gone_at = now()
        self.greeted = bool(timeline.entries)
        self.ear = Ear(resting=timeline.state.get("resting") is True, early=place.far)
        self.mouth = Mouth(timeline)
        self.detector: Detector | None = None
        self.speech: Entry | None = None  # being said now
        self.looking = -1  # the phrase its name is looked for in before that is over
        self.named_at = (-1, 0)  # the phrase it was found in, and its speech until then
        self.sounds: deque[Sound] = deque()
        self.current: Sound | None = None  # the one being made into words
        self.pcm: dict[int, bytes] = {}  # of the words not answered yet, by entry
        self.spoke_at = now()
        self.answer: Answer | None = None
        self.nudge: float | None = None  # when to ask for the rest; 0 once asked
        self.called = False  # by its name, and nothing said since has been answered
        self.correct = False
        self.notes: list[str] = []
        self.tell: list[str] = list(timeline.state.get("tell") or [])
        self.again_at = 0  # the frame of what ``place.again`` asks for
        self.facts, self.facts_at, self.reading_facts = Facts(), 0.0, False
        self.failures = self.mind_failures = self.play_failures = 0
        self.rested_at: float | None = now()
        self._take_up()

    def _take_up(self) -> None:
        """What a process that ended left half-way."""
        self.timeline.shift(self.timeline.state.get("frames") or 0)
        for entry in self.timeline.of("heard", "open"):
            self.timeline.remove(entry)
            self._again()
        for entry in self.timeline.of("said", "out"):
            entry.state = "cut"
        for entry in self.timeline.of("ask", "open"):
            entry.state = "cut"
        for part in self.parts:
            part.take_up()

    # --- the queue

    def post(self, kind: str, **fields: Any) -> None:
        self.events.put_nowait((kind, fields))

    async def run(self) -> None:
        self._spawn(self._ticker())
        try:
            while not self.closed:
                kind, fields = await self.events.get()
                if self.falling and kind not in ("last_words", "close"):
                    continue
                self.handle(kind, fields)
            if self.stopped:
                await self._leave()
        finally:
            for task in list(self.tasks):
                task.cancel()
            if self.detector is not None:
                self.detector.close()
            await self.mind.close()
            self.ports.closed(self)
            self.over.set()

    async def _leave(self) -> None:
        """What has not ended in time stands in the file as it was: the next talk tells it."""
        try:
            async with asyncio.timeout(LEAVE_S):
                for part in self.parts:
                    await part.leave()
        except TimeoutError:
            log.warning("voice: a closed talk could not send all it had taken")
        self.save()

    def handle(self, kind: str, fields: dict) -> None:
        try:
            getattr(self, f"_on_{kind}")(**fields)
        except Exception:
            log.exception("voice: %s failed", kind)
            self._fall("error")

    async def end(self, reason: str) -> None:
        self.post("close", reason=reason)
        await self.over.wait()

    def _spawn(self, work: Awaitable) -> None:
        task = asyncio.ensure_future(work)
        self.tasks.add(task)

        def ended(done: asyncio.Task) -> None:
            self.tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                log.error("voice: a task failed", exc_info=done.exception())
                self.post("fail", reason="error")

        task.add_done_callback(ended)

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            self.post("tick")

    # --- what the parts use (``parts.Host``)

    def save(self) -> bool:
        state = self.timeline.state
        state["resting"], state["tell"] = self.ear.resting, self.tell
        state["frames"] = self.ear.received
        saved = self.timeline.save()
        if not saved and self.timeline.taken:
            self._on_close("taken")
        return saved

    def page(self, **message: Any) -> None:
        if self.send is not None:
            self.send(message)

    def note(self, text: str) -> None:
        self.notes.append(text)

    def work(self, job: Awaitable[Any], then: Callable[[Any], None]) -> None:
        async def run() -> None:
            try:
                result = await job
            except Exception as exc:  # noqa: BLE001 - ``then`` judges it
                result = exc
            self.post("worked", then=then, result=result)

        self._spawn(run())

    def _on_worked(self, then: Callable[[Any], None], result: Any) -> None:
        then(result)

    def say(self, text: str, source: str) -> Line | None:
        if source == "own" and self.send is None:
            self.tell.append(text)
            return None
        line = self.mouth.add(text, source)
        if line is not None:
            if self.ear.resting:
                self._wake(False)
            self._pump()
        return line

    def talk_over(self) -> None:
        self.mouth.over = True
        self._pump()

    def drop(self, source: str) -> None:
        lines = self.mouth.of(source)
        mine = lines or self.answer is not None and self.answer.source == source
        if mine and not any(line.entry is not None for line in lines):
            self._stop_voice("Something else came first.", by_them=False)

    def so_far(self, but: Iterable[Entry] = ()) -> list[str]:
        said = [e for e in self.timeline.entries if e.kind in ("heard", "said") and e.text]
        before = self.timeline.state.get("before") or []
        lines = [self.line(e) for e in said if e not in but]
        return [*before, *lines][-LINES_TOLD:]

    # --- the page

    def _on_page(self, send: Callable[[dict], None]) -> None:
        """A page is on the line: the first one, or the same one back."""
        if (old := self.send) is not None:
            self._on_gone(old)
            old({"type": "ended", "reason": "taken", "text": ""})
        self.send = send
        self.page(type="started", id=self.timeline.id)
        self._spawn(self._listen(send))
        self.ear.stir(self.now())
        if self.timeline.of("heard", "waiting"):
            self.ask()
        elif not self.greeted:
            if self.place.greets:
                self.ask(GREET)
            else:
                self.ear.rest()
        self.greeted = True

    def _on_gone(self, send: Callable[[dict], None], update: bool = False) -> None:
        """The page is gone: what it was playing was not heard, and what was being heard is
        asked for again. ``update``: this process stops, and the page goes on with the next."""
        if self.send is not send:
            return
        clean = update and not self.mid_phrase()
        for part in self.parts:
            part.line_breaks(clean)
        if self.sounds or self.current or (self.speech and self.ear.speaking):
            if not self.ear.resting:
                self._again()
        self._drop_hearing()
        unheard = self.answer
        self._stop_voice("The line was lost.", by_them=False)
        if unheard is not None and not unheard.taken:
            for entry in unheard.asked:
                entry.state = "waiting"
        self.nudge = None
        self.send, self.gone_at = None, self.now()
        if self.detector is not None:
            self.detector.close()
            self.detector = None
        self.ear.gap("the line was lost")
        for part in self.parts:
            part.line_lost()
        self.save()  # the page may come back to another web process

    async def _listen(self, send: Callable[[dict], None]) -> None:
        """Keep a detector open for as long as this page is on the line."""
        failures = 0
        while self.send is send:
            try:
                detector = await self.ports.open_detector()
                self.post("detector", send=send, detector=detector)
                async for chances in detector:
                    failures = 0
                    self.post("judged", detector=detector, chances=chances)
            except SpeechFailed as exc:
                log.info("voice: the detector: %s", exc)
            if self.send is not send:
                return
            self.post("detector_lost")
            failures += 1
            if failures >= FAILURES:
                self.post("fail", reason="speech: detector")
                return
            await asyncio.sleep(RETRY_S * failures)

    def _on_detector(self, send: Callable[[dict], None], detector: Detector) -> None:
        if self.send is not send:
            detector.close()
            return
        self.detector = detector
        self.ear.new_detector()
        self.page(type="listening")
        if self.ear.resting:
            self.page(type="resting", beep=False)

    def _on_detector_lost(self) -> None:
        self.detector = None
        self._heard_event(self.ear.gap("the detector was lost"))

    def _on_sound(self, pcm: bytes) -> None:
        if self.detector is not None:
            self.ear.sound(pcm, self.now())
            self.detector.write(pcm)

    def _on_mic_off(self) -> None:
        self._heard_event(self.ear.gap("the microphone was turned off or changed"))

    def _on_interrupts(self, on: bool) -> None:
        self.ear.interrupts = on

    def _on_listen(self) -> None:
        """They tapped to talk."""
        if self.ear.resting:
            self._wake(True)

    def _on_press(self) -> None:
        """The headset's button, or a tap in the kitchen: "listen to me now". It stops what is
        being said, and holds what the parts were about to send, as speech would. The page is
        always told ``awake``, or it tells the press again on its next line."""
        if self.ear.resting:
            self._wake(True)
            return
        self._stop_voice("They asked to be listened to.")
        self.ear.stir(self.now())
        for part in self.parts:
            part.speech(self.ear.received)
        self._unheard(self.ear.received, "they pressed the headset")
        self.page(type="awake", beep=True)
        self.save()

    # --- hearing

    def _on_judged(self, detector: Detector, chances: list[float]) -> None:
        if detector is self.detector:
            for chance in chances:
                for event in self.ear.judged(chance, over=self.mouth.speaking):
                    self._heard_event(event)

    def _heard_event(self, event: hearing.Event) -> None:
        match event:
            case hearing.Began() if not self.ear.resting:
                # It holds its place on the timeline from its first sound.
                self.speech = self._new_speech(event.frame)
                self.mouth.held = not event.over
                self.page(type="hearing", on=True, duck=event.over)
                for part in self.parts:
                    part.speech(event.frame)
            case hearing.CutIn() if not self.mouth.over:  # else they spoke before it began
                self._stop_voice("They talked over it.")
                self.mouth.held = True
            case hearing.Phrase():
                self._phrase(event)
            case hearing.Missed():
                self._unheard(event.frame, "said over the voice, which was not to be interrupted")
            case hearing.Gap():
                if event.speaking:
                    self._drop_speech()
                asked = not self.ear.resting and self._unheard(self.ear.received, event.why)
                if event.speaking and not asked:
                    self._again()
                self._settle()
            case hearing.GoesOn() if self.looking < 0:
                self.looking = event.frame
                self._spawn(self._check_early(event))
            case hearing.Unclear():
                self._spawn(self._look(self.ear.first, event.pcm))
            case hearing.Rest():
                self._rest(event.why, event.quiet)

    def _new_speech(self, frame: int) -> Entry:
        return self.timeline.add("heard", state="open", frame=frame)

    def _drop_speech(self) -> None:
        if self.speech is not None:
            self.timeline.remove(self.speech)
            self.speech = None
            self.page(type="hearing", on=False, duck=False)
            self.page(type="status", text="no_words")

    def _drop_hearing(self) -> None:
        """Nothing of what is being heard is for it any more."""
        self._drop_speech()
        for sound in [*self.sounds, *([self.current] if self.current else [])]:
            self.ear.heard(sound.frame)
            if sound.entry is not None:
                self.timeline.remove(sound.entry)
        self.sounds.clear()
        self.current = None
        self.mouth.held = False

    def _phrase(self, phrase: hearing.Phrase) -> None:
        entry, self.speech, named = self.speech, None, False
        if self.ear.resting:
            entry = None
        else:
            self.spoke_at = self.now()
            self.page(type="hearing", on=False, duck=False)
            if phrase.blip and not any(part.holds() for part in self.parts):
                if entry is not None:
                    self.timeline.remove(entry)
                self.ear.heard(phrase.frame)
                self.page(type="status", text="no_words")
                self._unheard(phrase.frame, "a short sound over the voice")
                return
            named = self.named_at[0] == phrase.frame
            if named and phrase.spoken - self.named_at[1] < AFTER_NAME:
                self.timeline.remove(entry)
                self.ear.heard(phrase.frame)
                return
            entry = entry or self._new_speech(phrase.frame)
        sound = Sound(phrase.pcm, phrase.frame, entry, named, phrase.blip, phrase.spoken)
        sound.still = phrase.still
        self.sounds.append(sound)
        self._next_sound()

    def _next_sound(self) -> None:
        """One at a time, so that they come back in the order they were said."""
        if self.current is not None or not self.sounds:
            return
        sound = self.current = self.sounds.popleft()
        if sound.entry is None and self.ear.resting:
            if self.looking != sound.frame:  # else that look answers first
                self._spawn(self._check_name(sound))
            return
        # Said right after its name, before that was found, when there is no entry yet.
        sound.entry = sound.entry or self._new_speech(sound.frame)
        pcm = sound.pcm
        # Short pieces are misheard: one that goes on from unanswered words is heard together
        # with them, unless something was said in between.
        waiting = self.timeline.of("heard", "waiting")
        before = [self.pcm.get(entry.n, b"") for entry in waiting]
        if waiting and all(before) and not self.timeline.after(waiting[0].n, "said"):
            whole = b"".join([*before, pcm])
            if len(whole) <= hearing.LONGEST * hearing.FRAME_BYTES and not sound.named:
                sound.joined, pcm = waiting, whole
        self._spawn(self._hear(sound, pcm))

    async def _check_name(self, sound: Sound) -> None:
        try:
            woke, goes_on = await self.ports.called(sound.pcm)
        except SpeechFailed as exc:
            log.info("voice: its name could not be looked for: %s", exc)
            self.post("called", sound=sound, woke=None, goes_on=False)
        else:
            self.post("called", sound=sound, woke=woke, goes_on=goes_on)

    async def _check_early(self, heard: hearing.GoesOn) -> None:
        """One that fails or finds nothing leaves it to the check at the phrase's end."""
        woke = goes_on = False
        with contextlib.suppress(SpeechFailed):
            woke, goes_on = await self.ports.called(heard.pcm)
        self.post("called_early", heard=heard, woke=woke, goes_on=goes_on)

    def _on_called_early(self, heard: hearing.GoesOn, woke: bool, goes_on: bool) -> None:
        self.looking = -1
        ear, sound = self.ear, self.current
        if woke and ear.resting and ear.speaking and ear.first == heard.frame:
            self.named_at = (heard.frame, 0 if goes_on else heard.spoken)
            self._wake(True, named=True)
            self.called = True
            self._heard_event(hearing.Began(heard.frame, over=False))
        elif sound is not None and sound.entry is None and sound.frame == heard.frame:
            # The phrase ended meanwhile. A look at all of it may mishear what this one heard.
            if woke:
                more = sound.spoken - heard.spoken >= AFTER_NAME
                self._on_called(sound, True, goes_on or more)
            else:
                self._spawn(self._check_name(sound))

    def _on_called(self, sound: Sound, woke: bool | None, goes_on: bool) -> None:
        if sound is not self.current:
            return
        self.current = None
        if self._speech_failed(woke is None, "speech: its name"):
            return
        if woke:
            self._wake(True, named=True)
            self.called = True
        if woke and goes_on:
            sound.named, sound.entry = True, self._new_speech(sound.frame)
            self.sounds.appendleft(sound)
        elif sound.still and not woke:
            self.current = sound
            self._spawn(self._hear(sound, sound.pcm))
            return
        else:
            self.ear.heard(sound.frame)
        self._next_sound()

    async def _hear(self, sound: Sound, pcm: bytes) -> None:
        reply = None
        try:
            reply = await self.ports.hear(pcm)
        except SpeechFailed as exc:
            log.info("voice: words were not made out: %s", exc)
        self.post("words", sound=sound, pcm=pcm, reply=reply)

    def _on_words(self, sound: Sound, pcm: bytes, reply: dict | None) -> None:
        if sound is not self.current:
            return
        self.current = None
        self.ear.heard(sound.frame)
        if self._speech_failed(reply is None, "speech: hearing"):
            return
        said = [entry.text for entry in self.timeline.of("said")[-8:]]
        found = read_words(reply or {}, self.place.name if sound.named else None)
        echo = found is not None and is_echo(found.plain, said, sound.blip)
        if found is not None and found.plain and not echo:
            if sound.entry is None:
                if self.ear.resting:
                    self._wake(True, named=True)
                sound.entry = self._new_speech(sound.frame)
            self._has_words(sound, pcm, found)
        elif sound.entry is None:
            pass  # begun as it fell asleep, and not for it: nobody is told
        else:
            self.timeline.remove(sound.entry)
            other = found is not None and found.other_voice
            self.page(type="status", text="other_voice" if other else "no_words")
            left = len(pcm) / 2 / hearing.RATE - (found.other_s if found else 0.0)
            if echo or other and found.other_s >= OTHER_S and left <= OTHER_LEFT_S:
                for part in self.parts:
                    part.echo(sound.frame)
            elif not self._unheard(sound.frame, "another voice" if other else "no words in it"):
                # After a question it may have been a short answer.
                if reply is None or found is None or not other and self._just_asked(sound.entry.at):
                    self._again(sound.frame)
        self._next_sound()
        self._settle()

    def _has_words(self, sound: Sound, pcm: bytes, found: hearing.Words) -> None:
        if sound.joined and found.plain == " ".join(e.text for e in sound.joined):
            answer = self.answer
            written = answer is not None and answer.done and answer.asked == sound.joined
            if all(
                e.more.get("asked") == e.text and (written or e.state == "answered")
                for e in sound.joined
            ):
                # The new sound added nothing: no answer would follow for the parts to wait for.
                self.timeline.remove(sound.entry)
                self.page(type="status", text="nothing")
                for part in self.parts:
                    part.echo(sound.frame)
                return
        entry = sound.joined[0] if sound.joined else sound.entry
        for other in [*sound.joined, sound.entry]:
            if other is not entry:
                self.timeline.remove(other)
        if entry.text != found.plain:
            entry.more.pop("eligible", None)
            if any("went" in e.more for e in sound.joined):
                # Joined speech keeps its page number, but the chat needs the revised words.
                entry.more.pop("went", None)
                entry.more["revision"] = sound.entry.n
        entry.text, entry.state = found.plain, "waiting"
        entry.more |= {"marked": found.marked, "sent": found.sent}
        # With its name in the sound it is not heard again together with the next.
        self.pcm[entry.n] = b"" if sound.named else pcm
        self.ear.stir(self.now())
        self.nudge = None
        if sound.frame >= self.again_at:
            self._not_again()
        # Words that grow keep their first phrase's number, so the page knows a new matter.
        first = self.timeline.of("heard", "waiting")[0].n
        self.page(type="you", n=first, text=" ".join(self._unanswered()))
        if any([part.heard(entry, sound.frame) for part in self.parts]):
            self._answered([entry])
            self.called = False
            self.page(type="status", text="nothing")

    def _settle(self) -> None:
        """Once nobody speaks and every phrase has its words: answer them, or go on with what
        was held while they were made out."""
        if self.ear.speaking or self.sounds or self.current:
            return
        self.mouth.held = False
        waiting = self.timeline.of("heard", "waiting")
        if self.send is not None and waiting and self.nudge is None and not self.mouth.over:
            if self.answer is None or self.answer.asked_text != self._unanswered():
                self.ask()
        self._pump()
        self.save()

    def _unheard(self, frame: int, why: str) -> bool:
        return any([part.unheard(frame, why) for part in self.parts])

    def _again(self, frame: int | None = None) -> None:
        """Ask them to say again what was not made out: a sound that began at ``frame``, else
        what has just been lost."""
        self.again_at = self.ear.received if frame is None else frame
        if self.place.again not in self.tell:
            self.tell.append(self.place.again)

    def _not_again(self) -> None:
        """They have gone on in words. Asked to repeat, they would think these were not
        understood, and say what they want twice (#6897)."""
        again = self.place.again
        self.tell = [text for text in self.tell if text != again]
        # On its way to being said; one that has begun is theirs to talk over.
        self.mouth.lines = [
            line for line in self.mouth.lines if line.text != again or line.entry is not None
        ]

    def _just_asked(self, at: float) -> bool:
        """Whether a sound that began ``at`` came soon after a question, with no words yet."""
        if self.timeline.of("heard", "waiting"):
            return False
        said = self.timeline.of("said")
        if not said or "?" not in said[-1].text or said[-1].text == self.place.again:
            return False
        if any(entry.n > said[-1].n for entry in self.timeline.of("heard", "answered")):
            return False  # the answer to those words may not have been said yet (#7086)
        # By the clock on the wall: the question may be from before a deploy.
        return at - said[-1].more.get("over", said[-1].at) < ASKED_S

    def _speech_failed(self, failed: bool, reason: str) -> bool:
        """Counts what the speech service did not do; True when the talk ends for it."""
        self.failures = self.failures + 1 if failed else 0
        if self.failures >= FAILURES:
            self._fall(reason)
        return self.failures >= FAILURES

    async def _look(self, frame: int, pcm: bytes) -> None:
        """Speech goes on though it should rest: is it words?"""
        with contextlib.suppress(SpeechFailed):  # else it is heard to its end
            found = read_words(await self.ports.hear(pcm))
            self.post("looked", frame=frame, words=found.plain)

    def _on_looked(self, frame: int, words: str) -> None:
        if self.ear.speaking and self.ear.first == frame and not words and not self.ear.resting:
            self._rest("sound goes on with no words in it")

    # --- resting

    def _rest(self, why: str, quiet: bool = False) -> None:
        log.info("voice: rests: %s", why)
        self._drop_hearing()
        waiting = self.timeline.of("heard", "waiting")
        if waiting and self.answer is None:
            self.tell.append(UNANSWERED)
        self._answered(waiting)
        self.ear.rest(self.now() if quiet else None)
        self.nudge, self.rested_at, self.called = None, self.now(), False
        self.page(type="resting", beep=True)
        for part in self.parts:
            part.rests()
        self.save()

    def _wake(self, beep: bool, named: bool = False) -> None:
        still = self._still()
        if not named and not still:
            self._drop_hearing()
        self.ear.wake(self.now(), named or still)
        if still and not named and self.ear.speaking:
            self._heard_event(hearing.Began(self.ear.first, over=False))
        self.rested_at, self.facts_at = None, 0.0
        self.page(type="awake", beep=beep)
        self._spawn(self.mind.warm())
        self.save()

    def _still(self) -> bool:
        """Whether something they began to say just after it fell asleep is being heard."""
        sounds = [*self.sounds, *([self.current] if self.current else [])]
        return self.ear.still or any(sound.still for sound in sounds)

    def mid_phrase(self) -> bool:
        """Whether something said to it is still on its way: being spoken, being made into
        words, or not answered; or it may yet begin, just after it fell asleep. As its answer
        begins, they listen: a line cut then loses no words of theirs, and the answer is given
        again."""
        if self.ear.resting:
            return self._still() or self.ear.dozes(self.now())
        hears = self.ear.speaking or self.ear.loud or self.sounds or self.current
        return bool(hears or self.timeline.of("heard", "waiting"))

    # --- thinking

    def _unanswered(self) -> list[str]:
        return [entry.text for entry in self.timeline.of("heard", "waiting")]

    def _answered(self, entries: list[Entry]) -> None:
        for entry in entries:
            if entry.state == "waiting":
                entry.state = "answered"
            self.pcm.pop(entry.n, None)

    def ask(self, note: str = "", source: str = "", only: re.Pattern | None = None) -> None:
        if self.answer is not None or self.mouth.busy:
            self._stop_voice("They spoke.")
        asked = self.timeline.of("heard", "waiting")
        for heard in asked:
            heard.more["asked"] = heard.text  # it may grow before the answer is written
        notes, self.notes = self.notes, []
        so_far = self.so_far(but=asked)
        tells = [text for part in self.parts for text in part.tells(asked)]
        if self.place.clock:
            tells.insert(0, f"The clock: {datetime.now():%A %d %B %Y, %H:%M}")
        entry = self.timeline.add("ask", state="open")
        words = [e.text for e in asked]
        self.answer = Answer(entry, asked, words, note, notes, self.now(), source, only)
        self._spawn(
            self._think(
                entry.n,
                Ask(
                    words=" ".join(e.more.get("marked") or e.text for e in asked),
                    notes=(*notes, *tells, *([note] if note else [])),
                    so_far=tuple(so_far),
                    facts=self.facts.lines if self.place.facts else None,
                ),
            )
        )

    def waiting(self) -> list[str]:
        return sorted(text for kind, text in self.facts.rows if kind == "asks")

    def line(self, entry: Entry) -> str:
        return told(entry, self.place.speaker)

    async def _think(self, n: int, ask: Ask) -> None:
        try:
            async for piece in self.mind.ask(ask):
                self.post("piece", n=n, piece=piece)
        except MindFailed as exc:
            log.info("voice: the quick model: %s", exc)
            self.post("mind_gone", n=n)
        else:
            self.post("written", n=n)

    def _is_now(self, n: int) -> bool:
        return self.answer is not None and self.answer.entry.n == n and not self.answer.done

    def _on_piece(self, n: int, piece: Sentence | Wish) -> None:
        if not self._is_now(n):
            return
        if isinstance(piece, Wish):
            self.answer.wishes.append(piece.text)
        elif self.answer.only is None or self.answer.only.search(piece.text):
            self.answer.written.append(piece.text)
            self.say(piece.text, self.answer.source)

    def _on_written(self, n: int) -> None:
        if not self._is_now(n):
            return
        answer, self.mind_failures = self.answer, 0
        answer.done, answer.entry.state = True, "done"
        if not answer.written and not answer.wishes:
            self.answer = None
            self.page(type="status", text="nothing")
            if answer.asked and self.nudge is None:
                self.nudge = self.now() + NUDGE_S  # they may go on
            else:
                self._answered(answer.asked)  # asked already: it was noise
                self.nudge = None
                for part in self.parts:
                    part.written([], answer.asked, [])
        else:
            lines = self.mouth.of(answer.source)
            # Else once it is heard to begin.
            if answer.wishes or not lines or any(line.entry is not None for line in lines):
                self._answered(answer.asked)
            answer.taken = any(
                [part.written(answer.wishes, answer.asked, lines) for part in self.parts]
            )
            self.nudge = None
            self._answer_over()
        if answer.asked:
            self.called &= self.nudge is not None  # else that was the answer to it
            self.ports.record(
                {
                    "id": f"{self.timeline.id}:{n}",
                    "heard": " ".join(answer.asked_text),
                    "reply": " ".join([*answer.written, *(f">> {w}" for w in answer.wishes)]),
                    "ms": round((self.now() - answer.started) * 1000),
                }
            )
        self.save()

    def _on_mind_gone(self, n: int) -> None:
        """One new process, and then the talk ends."""
        if not self._is_now(n):
            return
        self.mind_failures += 1
        if self.mind_failures > 1:
            self._fall("no answer")
        elif self.answer.written and not self.answer.asked:
            self.answer.done = True  # what it had written is said
            self._answer_over()
        else:
            # Asked again whole: it may have been about to write what they want done.
            answer = self.answer
            self._stop_voice("Your answer broke off.", by_them=False)
            if answer.written:
                broke = BROKE.format(written=" ".join(answer.written))
                self.notes = [*answer.notes, *self.notes, broke]
            self.ask(answer.note, answer.name, answer.only)

    def _answer_over(self) -> None:
        answer = self.answer
        if answer is not None and answer.done:
            lines = self.mouth.of(answer.source)
            if all(line.state in ("played", "cut") for line in lines):
                self.answer = None

    # --- facts

    async def _read_facts(self) -> None:
        self.post("facts", facts=await self.ports.facts())

    def _on_facts(self, facts: Facts) -> None:
        old, self.facts, self.reading_facts = self.facts, facts, False
        if self.answer is not None and self.answer.asked:
            # It plays to its end, and is put right after it if need be.
            self.correct |= (facts.known, facts.rows) != (old.known, old.rows)

    # --- saying

    def _pump(self) -> None:
        if self.send is None:
            return
        if (line := self.mouth.to_make()) is not None:
            self._spawn(self._make(line.n, line.text, RETRY_S * self.failures))
        given = self.mouth.give(self.now())
        for line in given:
            self.page(type="say", n=line.n, text=line.text, wav=line.wav)
            # One still being written may yet say what they want done: a process that ends now
            # must not have it as answered.
            if self.answer and self.answer.done and line.source == self.answer.source:
                self._answered(self.answer.asked)
        if given:
            self.save()

    async def _make(self, n: int, text: str, delay: float) -> None:
        await asyncio.sleep(delay)
        wav = None
        try:
            wav = await self.ports.say(text)
        except SpeechFailed as exc:
            log.info("voice: no sound was made: %s", exc)
        self.post("made", n=n, wav=wav)

    def _on_made(self, n: int, wav: bytes | None) -> None:
        self.mouth.made(n, wav)
        if not self._speech_failed(wav is None, "speech: saying"):
            self._pump()

    def _on_played(self, n: int) -> None:
        line = self.mouth.played(n, self.ear.received, self.now())
        if line is None:
            return
        self.play_failures = 0
        self.ear.stir(self.now())
        self._answer_over()
        for part in self.parts:
            part.played(line)
        self.save()

    def _on_failed(self) -> None:
        """The page could not play a line."""
        self.play_failures += 1
        self._stop_voice("It could not be played.", by_them=False)
        if self.play_failures >= FAILURES:
            self._fall("playback")
        else:
            self._settle()

    def _stop_voice(self, why: str, by_them: bool = True) -> None:
        """Nothing more of what is being written or said is wanted."""
        lines = [line for line in self.mouth.lines if line.state != "played"]
        out = self.mouth.speaking
        held = self.mouth.held
        stopped = self.mouth.stop()
        self.mouth.held = held
        answer, self.answer = self.answer, None
        if answer is not None and not answer.done:
            self.mind.interrupt()
            answer.entry.state = "cut"
            # It may have been about to say that they want something done: they are answered
            # again, together with what they say now.
            for entry in answer.asked:
                entry.state = "waiting"
            if not answer.written:
                self.notes = [*answer.notes, *self.notes]
        if stopped.missed:
            self.note(f"{why} Heard: {stopped.heard or 'nothing'} Not heard: {stopped.missed}")
        # The talk's own line that never began is said later.
        self.tell[:0] = [x.text for x in lines if x.source == "own" and x.entry is None]
        if out:
            self.page(type="stop")
        if lines:
            for part in self.parts:
                part.stopped(lines, by_them)

    # --- time

    def _on_tick(self) -> None:
        now = self.now()
        if self.send is None:
            if now - self.gone_at > KEEP_S:
                self.closed = True  # saved when the page left; another process may have it
            return
        if self.mouth.overdue(now):
            self._on_failed()
            return
        if self.mouth.over and not (self.mouth.busy or self.answer):
            self.mouth.over = False
            self._settle()  # what they said meanwhile
        hears = bool(self.ear.speaking or self.sounds or self.current)
        if not (hears or self.mouth.busy or self.answer or self.nudge or self.ear.resting):
            if self.timeline.of("heard", "waiting"):
                self.nudge = now + NUDGE_S  # their answer was stopped, and nothing followed
        busy = bool(self.mouth.busy or self.answer or self.tell or self.nudge is not None)
        # Hearing does not keep it awake: the ear knows whether that began in time.
        holds = busy or any(part.holds() for part in self.parts)
        for event in self.ear.tick(now, idle=not holds):
            self._heard_event(event)
        if self.ear.resting:
            if self.rested_at is not None and now - self.rested_at > MIND_KEPT_S:
                self.rested_at = None
                self._spawn(self.mind.close())
        every = RESTING_FACTS_S if self.ear.resting else FACTS_S
        if self.place.facts and now >= self.facts_at and not self.reading_facts:
            self.reading_facts, self.facts_at = True, now + every
            self._spawn(self._read_facts())
        still = now - max(self.spoke_at, self.mouth.last_end) > CALM_S
        if not (hears or self.mouth.busy or self.answer) and still:
            if self.nudge and now > self.nudge:
                self.nudge = 0
                self.ask(self.called and self.place.called or NUDGE)
            elif self.tell and self.nudge is None:
                self.say(self.tell.pop(0), "own")
            elif self.ear.resting:
                pass
            elif self.correct and self.nudge is None:
                self.correct = False
                self.ask(CORRECT)
        if self.ear.resting:  # what the room says is nothing to it, but for its name
            hears = self.ear.speaking and self.ear.done - self.ear.first < NAME_FRAMES
            hears = hears or self._still() or bool(self.sounds or self.current)
        for part in self.parts:
            busy = bool(self.mouth.busy or self.answer or self.tell or self.nudge is not None)
            busy = busy or bool(self.timeline.of("heard", "waiting"))
            part.tick(now, calm=still and not busy and not hears)

    # --- the end

    def _on_fail(self, reason: str) -> None:
        self._fall(reason)

    def _fall(self, reason: str) -> None:
        """The talk cannot go on: say so, and why nothing was lost in silence."""
        if self.falling or self.closed:
            return
        log.warning("voice: the talk ends: %s", reason)
        self.falling = True
        self._stop_voice("The talk ended.", by_them=False)
        told = [*self.tell, *(part.closing() for part in self.parts)]
        if self.timeline.of("heard", "waiting"):
            told.append(UNANSWERED)
        text = " ".join(dict.fromkeys([self.place.fell, *filter(None, told)]))
        self.tell = []
        self._spawn(self._last_words(reason, text))

    async def _last_words(self, reason: str, text: str) -> None:
        wav = b""
        if self.send is not None and not reason.startswith("speech"):
            with contextlib.suppress(SpeechFailed, TimeoutError):
                wav = await asyncio.wait_for(self.ports.say(text), LAST_WORDS_S)
        self.post("last_words", reason=reason, text=text, wav=wav)

    def _on_last_words(self, reason: str, text: str, wav: bytes) -> None:
        self.page(type="fallback", reason=reason, text=text, wav=wav)
        self.save()
        self.closed = True

    def _on_close(self, reason: str, by_them: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        self.stopped = by_them and not self.falling
        told = [] if self.falling else [part.closing(self.stopped) for part in self.parts]
        self._stop_voice("The talk ended.", by_them=False)
        self._drop_hearing()
        # Whoever taps it off has closed the page's line by now: the next talk tells them.
        self.timeline.state["untold"] = list(filter(None, told))
        if not self.timeline.taken:
            self.save()
        self.page(type="ended", reason=reason, text=" ".join(filter(None, told)))
