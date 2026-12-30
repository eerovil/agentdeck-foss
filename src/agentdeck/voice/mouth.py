"""What is said aloud: lines wait here, are made into sound one at a time, go to the page in
order, and end up played or cut. Only a line played to its end counts as heard."""

from __future__ import annotations

import io
import re
import time
import wave
from dataclasses import dataclass

from .timeline import Entry, Timeline

SLACK_S = 10.0  # a line that has not ended this long after it should have was not played


@dataclass
class Line:
    n: int
    text: str
    source: str  # whose line: "answer:<n>", "own", and later a request's or a reply's
    state: str = "queued"  # making, ready, out, and at last played or cut
    wav: bytes = b""
    seconds: float = 0.0
    given: float = 0.0
    entry: Entry | None = None  # on the timeline, from when the page got it
    ended: int | None = None  # the ear's frame when it was played to its end


@dataclass(frozen=True)
class Stopped:
    """What was heard of the lines that were stopped, and what was not."""

    heard: str
    missed: str


def speakable(text: str) -> str:
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+|[*`|]+|(?<!\w)#+\s", "", text)
    return " ".join(re.sub(r"[#_]", " ", text).split())


def seconds(wav: bytes) -> float:
    try:
        with wave.open(io.BytesIO(wav)) as sound:
            return sound.getnframes() / sound.getframerate()
    except (wave.Error, EOFError, ZeroDivisionError):
        return 0.0


class Mouth:
    def __init__(self, timeline: Timeline) -> None:
        self.timeline = timeline
        self.lines: list[Line] = []  # not yet settled, and the settled ones of a live source
        self.count = 0
        self.held = False  # somebody is speaking: nothing new goes to the page
        self.over = False  # but this has waited too long, and goes over their talk
        self.last_end = 0.0

    @property
    def speaking(self) -> bool:
        return any(line.state == "out" for line in self.lines)

    @property
    def busy(self) -> bool:
        return any(line.state not in ("played", "cut") for line in self.lines)

    def add(self, text: str, source: str) -> Line | None:
        text = speakable(text)
        if not re.search(r"\w", text):
            return None
        if not self.busy:
            self.lines = [line for line in self.lines if line.source == source]
        self.count += 1
        self.lines.append(Line(self.count, text, source))
        return self.lines[-1]

    def of(self, source: str) -> list[Line]:
        return [line for line in self.lines if line.source == source]

    def to_make(self) -> Line | None:
        """The next line to make into sound, unless one is being made."""
        if any(line.state == "making" for line in self.lines):
            return None
        line = next((line for line in self.lines if line.state == "queued"), None)
        if line is not None:
            line.state = "making"
        return line

    def made(self, n: int, wav: bytes | None) -> None:
        """``wav`` None: it could not be made, and is tried again."""
        for line in self.lines:
            if line.n == n and line.state == "making":
                line.state = "queued" if wav is None else "ready"
                line.wav, line.seconds = wav or b"", seconds(wav or b"")

    def give(self, now: float) -> list[Line]:
        """The lines that go to the page now, in order."""
        given = []
        for line in self.lines:
            if line.state in ("queued", "making") or self.held and not self.over:
                break
            if line.state == "ready":
                line.state, line.given = "out", now
                line.entry = self.timeline.add("said", line.text, "out", source=line.source)
                given.append(line)
        return given

    def played(self, n: int, frame: int, now: float) -> Line | None:
        for line in self.lines:
            if line.n == n and line.state == "out":
                line.state = line.entry.state = "played"
                line.wav, line.ended, self.last_end = b"", frame, now
                line.entry.more |= {"ended": frame, "over": time.time()}
                return line
        return None

    def overdue(self, now: float) -> bool:
        line = next((line for line in self.lines if line.state == "out"), None)
        return line is not None and now > max(line.given, self.last_end) + line.seconds + SLACK_S

    def stop(self) -> Stopped:
        """Nothing more of these lines is said."""
        heard = " ".join(line.text for line in self.lines if line.state == "played")
        left = [line for line in self.lines if line.state != "played"]
        for line in left:
            line.state = "cut"
            if line.entry is not None:
                line.entry.state = "cut"
        self.lines, self.held, self.over = [], False, False
        return Stopped(heard, " ".join(line.text for line in left))
