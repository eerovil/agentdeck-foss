"""One test talk with the voice conversation, inside the sealed container (#6415).

``voice_bench.py`` starts it; nothing here knows of the deck. The conversation's own code runs
as in production: only what it reaches outside for is played here (its ``Ports``), and its
helper, the deck chat and the owner are real models, reached through one socket (``/door``).

Sound: a phrase is samples of one value, its number in ``Stage.phrases``, and silence is zeros.
So the detector is exact, and what was heard is read back from the sound itself, also when the
conversation joins or cuts phrases. Lines play for as long as they would take to say.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
import sys
import tempfile
import time
import wave
from array import array
from datetime import UTC, datetime
from pathlib import Path

from agentdeck import meta_chat, note_text, voice_lines
from agentdeck.voice import chat, ear, mind, mouth, places, requests, talk, timeline
from agentdeck.voice.parts import History, Reply

# Measured in the voice log of 25-27 Dec 2026: 87 requests, from the helper's answer to their
# sending, and 59 phrases of the owner. Check them again when the voice or its speed changes.
CHARS_S = 21.0  # how fast Finnish is said, by both sides
LINE_S = 0.5  # and what each line of the voice takes besides
WORD_S = 0.4  # the shortest the owner speaks
HEAR_S = 0.2  # what the speech service takes for a phrase (198 of them: 0.06 s, slowest 0.16 s)
SAY_S = 0.4  # and to make a line into sound (a guess)
BREATH_S = 0.8  # this long after a voice stops, the owner may speak; a model adds its own time
FIXED_BREATH_S = 3.0  # with fixed lines: a quarter of the real pauses were shorter (32 of them)
SILENCES_S = (6.0, 20.0)  # after this much silence the owner is told of it, once each
PATIENCE_S = 10.0  # speech going on this long may be cut in on, asked once
DONE_S = 4.0  # nothing under way for this long, and the talk is over
END_S = 60.0  # how long what is under way at the end may still take
CLOSE_S = 5.0  # and the talk's own end
CHUNK = 3 * ear.FRAME_BYTES

OWNER_PROMPT = """You play a person who owns AgentDeck, a dashboard where AI agents do tasks for \
them. You talk in Finnish with its voice assistant, hands free, without a screen. Speak as in a \
relaxed phone call: usually one short sentence, in spoken Finnish.

Who you are and what you want from this talk, in this order:
{goals}

Each message tells what you just heard, or how long it has been silent. Reply with only the \
words you say next, or with one of these alone:
...  you say nothing now and listen on
END  you got everything through and the talk is over
React to what you hear as this person would: answer a question, correct a misunderstanding, ask \
when something is unclear. Bring up your next matter when the present one is settled. Say each \
matter once, unless it was not understood. Never invent matters that are not listed."""


class Model:
    """A model's process beyond the door, as ``mind.Mind`` uses a real one."""

    returncode = None

    def __init__(self, reader, writer) -> None:
        self.stdout, self.stdin = reader, writer

    @classmethod
    async def at(cls, door: str, model: str, system: str) -> Model:
        reader, writer = await asyncio.open_unix_connection(door, limit=4 * 1024 * 1024)
        writer.write((json.dumps({"model": model, "system": system}) + "\n").encode())
        return cls(reader, writer)

    def kill(self) -> None:
        self.stdin.close()

    async def wait(self) -> None:
        with contextlib.suppress(OSError):
            await self.stdin.wait_closed()


class Person:
    """The owner or the deck chat: one answer at a time, as it was written."""

    def __init__(self, door: str, model: str, system: str) -> None:
        self.start, self.model = lambda: Model.at(door, model, system), None

    async def answer(self, text: str) -> str:
        self.model = self.model or await self.start()
        line = {"type": "user", "message": {"role": "user", "content": text}}
        self.model.stdin.write((json.dumps(line) + "\n").encode())
        said = ""
        while raw := await self.model.stdout.readline():
            event = json.loads(raw)
            if event.get("type") == "result":
                if event.get("is_error"):
                    raise RuntimeError(str(event.get("result"))[:200])
                return said.strip()
            inner = event.get("event") or {}
            if inner.get("type") == "content_block_delta":
                said += inner["delta"].get("text") or ""
        raise RuntimeError("a model stopped")

    def close(self) -> None:
        if self.model is not None:
            self.model.kill()


class Ear:
    def __init__(self) -> None:
        self.out: asyncio.Queue = asyncio.Queue()

    def write(self, pcm: bytes) -> None:
        samples = memoryview(pcm).cast("h")
        self.out.put_nowait([float(samples[at] > 0) for at in range(0, len(samples), 512)])

    async def __aiter__(self):
        while (chances := await self.out.get()) is not None:
            yield chances

    def close(self) -> None:
        self.out.put_nowait(None)


class Stage:
    """The conversation's ``Ports``, the phone on its line, and all that was said, in ``rows``.
    It gives the conversation what ``routes_voice`` gives it: keep the two alike."""

    def __init__(self, case: dict, door: str, fixed: bool = False) -> None:
        self.case, self.began = case, time.monotonic()
        self.lines = list(case["lines"]) if fixed else None
        self.owner = Person(door, "sonnet", OWNER_PROMPT.format(goals=case.get("goals", "")))
        self.deck = Person(door, "opus", meta_chat.brief())
        command = mind.command("claude", "")
        self.door, self.model = door, command[command.index("--model") + 1]
        file, place = timeline.Timeline(Path(tempfile.mkdtemp()) / "talk.json"), places.DECK
        file.claim()
        thinks = mind.Mind(lambda: Model.at(door, self.model, place.prompt))
        self.chat = chat.Chat(self)
        self.talk = talk.Talk(place, self, file, thinks, [requests.Requests(self), self.chat])
        self.rows: list[dict] = []
        self.sent: list[dict] = []
        self.lost: list[dict] = []
        self.log: list[str] = []  # what the conversation notes of its own choices
        self.failed = ""
        self.phrases: list[str] = []  # phrase n is made of samples of the value n
        self.speaks_until = 0.0
        self.to_play: asyncio.Queue = asyncio.Queue()
        self.to_deck: asyncio.Queue = asyncio.Queue()
        self.deck_busy = 0
        self.took = 0.0  # when the deck chat took the message it answers
        self.replies: list[Reply] = []
        self.version = 0
        self.delays = {"request": 0, "follow": 0}

    def now(self) -> float:
        return time.monotonic() - self.began

    # --- the ports

    async def open_detector(self) -> Ear:
        return Ear()

    async def hear(self, pcm: bytes) -> dict:
        await asyncio.sleep(HEAR_S)
        samples = memoryview(pcm).cast("h")
        numbers = dict.fromkeys(samples[at] for at in range(0, len(samples), 512))
        return {"text": " ".join(self.phrases[n - 1] for n in numbers if n)}

    async def called(self, wav: bytes) -> tuple[bool, bool]:
        return False, False  # the owner here taps to talk again

    async def say(self, text: str) -> bytes:
        await asyncio.sleep(SAY_S)
        frames = max(1, round((LINE_S + len(text) / CHARS_S) / ear.FRAME_S))
        out = io.BytesIO()
        with wave.open(out, "wb") as sound:
            sound.setparams((1, 2, ear.RATE, 0, "NONE", ""))
            sound.writeframes(bytes(frames * ear.FRAME_BYTES))
        return out.getvalue()

    async def history(self) -> History:
        version = self.version
        # A case's steps, as [seconds into the message, words]; older code knows of none.
        done = [text for at, text in self.case.get("steps", ()) if self.now() >= self.took + at]
        steps = {"steps": tuple(done) if self.deck_busy else ()}
        return History(
            "leg",
            tuple(self.replies),
            newest_is_reply=bool(self.replies) and not self.deck_busy,
            unchanged=lambda: self.version == version,
            working=bool(self.deck_busy),
            **(steps if "steps" in History._fields else {}),
        )

    async def facts(self) -> talk.Facts:
        lines = self.case["facts"]
        waits = [line for line in lines if re.match(r"- \S+#\d+ .*\?$", line)]
        rows = frozenset(("asks", line.removeprefix("- ")) for line in waits)
        return talk.Facts(tuple(lines), frozenset({"waiting", "running", "merged"}), rows)

    async def check(self, text: str) -> str:
        return await self._once(chat.CHECK_PROMPT, text, chat.CHECK_S)

    async def finnish(self, text: str) -> str:
        return await self._once(chat.FINNISH_PROMPT, text, chat.FINNISH_S)

    async def _once(self, prompt: str, text: str, within: float) -> str:
        checker = mind.Mind(lambda: Model.at(self.door, self.model, prompt))
        try:
            async with asyncio.timeout(within):
                return " ".join([piece.text async for piece in checker.ask(mind.Ask(text))])
        finally:
            await checker.close()

    async def send(self, send_id, words, note, heard, unchanged, mine) -> tuple[str, str]:
        text = f"{words}\n\n{voice_lines.talk_line(note)}\n\n{voice_lines.ASK_VOICE_LINE_FI}"
        return self._to_deck("request", text)

    async def follow(self, send_id, text, mine) -> tuple[str, str]:
        return self._to_deck("follow", text)

    def _to_deck(self, kind: str, text: str) -> tuple[str, str]:
        words, _, rest = text.partition("\n\n")
        note = re.search(
            r"The helper read it as: (.+?) (?:The helper already|It has ack)", rest, re.S
        )
        sent = {
            "at": self.now(),
            "kind": kind,
            "text": words,
            "note": note[1].rstrip(".") if note else "",
        }
        # A case's updates from before the talk ride on its first message (#6502), where the
        # code under test has them.
        if not self.sent and self.case.get("missed") and hasattr(chat, "missed"):
            text = note_text.with_notes([chat.missed(self.case["missed"])], text)
        self.sent.append(sent)
        self.deck_busy += 1
        self.version += 1
        self.to_deck.put_nowait((kind, text))
        return "sent", ""

    def record(self, line: dict) -> None:
        self.log.append(f"{self.now():.1f} {json.dumps(line, ensure_ascii=False)}")
        if "dropped" in line:
            self.lost.append({"at": self.now(), "words": line["dropped"], "why": line["why"]})

    def closed(self, _talk) -> None:
        pass

    # --- the deck chat

    async def deck_chat(self) -> None:
        """Answers one message at a time, no sooner than the real one did (``*_s``)."""
        while True:
            kind, text = await self.to_deck.get()
            self.took = self.now()
            waits = self.case[f"{kind}_s"]
            due = time.monotonic() + waits[self.delays[kind] % len(waits)]
            self.delays[kind] += 1
            text += f"\n\n(Your tools have run for this message. {self.case['deck']})"
            said = await self.deck.answer(text)
            await asyncio.sleep(max(0.0, due - time.monotonic()))
            at = datetime.now(UTC).isoformat()
            self.deck_busy -= 1
            self.version += 1
            self.record({"deck_wrote": said})
            self.replies.append(Reply(len(self.replies), at, said, not self.deck_busy))

    # --- the phone

    def aloud(self, text: str) -> str:
        return mouth.speakable(chat.audible(text))

    def under_way(self) -> bool:
        talk = self.talk
        waits = talk.timeline.of("request", "settling", "asking", "ready", "trying", "unsure")
        seen = len(self.chat.history.replies) if self.chat.history is not None else 0
        unread = seen < len(self.replies) or self.chat.checking or self.chat._unread()
        return bool(waits or unread or talk.answer or talk.tell or talk.mouth.busy)

    def emit(self, message: dict) -> None:
        kind = message["type"]
        if kind == "say":
            theirs = any(message["text"] in self.aloud(r.text) for r in self.replies)
            row = {
                "who": "DECK" if theirs else "HELPER",
                "text": message["text"],
                "at": None,
                "end": None,
                "heard": None,
            }
            self.rows.append(row)
            seconds = mouth.seconds(message["wav"])
            self.to_play.put_nowait((message["n"], row, seconds))
        elif kind == "stop":
            for row in self.waiting():
                row["heard"], row["end"] = "cut" if row["at"] is not None else "never", self.now()
        elif kind == "fallback":
            self.failed = f"the conversation gave up: {message['reason']}"

    def waiting(self) -> list[dict]:
        """The lines that are playing or will."""
        return [row for row in self.rows if row["heard"] is None]

    async def player(self) -> None:
        while True:
            n, row, seconds = await self.to_play.get()
            if row["heard"] is None:
                row["at"] = self.now()
            while row["heard"] is None:
                await asyncio.sleep(0.03)
                if row["heard"] is None and self.now() - row["at"] >= seconds:
                    row["heard"], row["end"] = "whole", self.now()
                    self.talk.post("played", n=n)

    async def microphone(self) -> None:
        given, start = 0, time.monotonic()
        while True:
            speaks = time.monotonic() < self.speaks_until
            value = len(self.phrases) if speaks else 0
            self.talk.post("sound", pcm=array("h", [value] * (CHUNK // 2)).tobytes())
            given += 1
            ahead = start + given * CHUNK / 2 / ear.RATE - time.monotonic()
            await asyncio.sleep(max(0.0, ahead))

    # --- the owner

    async def speak(self, words: str) -> None:
        if self.talk.ear.resting:
            self.talk.post("listen")
            await asyncio.sleep(0.3)
        self.phrases.append(words)
        seconds = max(WORD_S, len(words) / CHARS_S)
        self.speaks_until = time.monotonic() + seconds
        row = {"who": "OWNER", "text": words, "at": self.now(), "end": None, "heard": "whole"}
        self.rows.append(row)
        await asyncio.sleep(seconds)
        row["end"] = self.now()

    async def decide(self, what: str) -> str:
        if self.lines is not None:  # the same lines whatever is answered
            return (self.lines.pop(0) if self.lines else "END") if "You heard" in what else "..."
        return await self.owner.answer(what)

    async def owner_talks(self) -> None:
        told, asked_over, silences, unsaid = 0, None, 0, ""
        breath = BREATH_S if self.lines is None else FIXED_BREATH_S
        since = self.now()  # when it last went silent
        while True:
            await asyncio.sleep(0.05)
            voice = [row for row in self.rows if row["who"] != "OWNER" and row["at"] is not None]
            if any(row["heard"] is None for row in voice) or self.waiting():
                first = next((r for r in voice[told:] if r["heard"] != "cut"), None)
                if first is None or first is asked_over or self.now() - first["at"] < PATIENCE_S:
                    continue
                asked_over = first
                heard, over = voice[told:], True
                what = f"You hear, and it still goes on: {spoken(heard, self.now())}"
            else:
                over = False
                ends = [row["end"] for row in self.rows if row["end"] is not None and row["at"]]
                since = max([since, *ends])
                quiet = self.now() - since
                if len(voice) > told and quiet >= breath:
                    what, silences = f"You heard: {spoken(voice[told:], self.now())}", 0
                    told = len(voice)
                elif silences < len(SILENCES_S) and quiet >= SILENCES_S[silences]:
                    what = f"[{SILENCES_S[silences]:.0f} seconds of silence]"
                    silences += 1
                else:
                    continue
            said = (await self.decide(unsaid + what)).replace("<br>", "").strip()
            unsaid = ""
            if said == "END":
                return
            if said.strip(". …") == "":
                continue
            if over and not self.waiting() or not over and self.waiting():
                if self.lines is not None:
                    self.lines.insert(0, said)
                else:  # both would begin at once: the owner gives way, and hears that first
                    unsaid = "[You did not get to say that.] "
                continue
            await self.speak(said)
            told = len([r for r in self.rows if r["who"] != "OWNER" and r["at"] is not None])
            silences = 0

    async def settle(self) -> None:
        """What is under way when the owner is done still comes: it belongs to the talk."""
        end = self.now() + END_S
        calm_from = self.now()
        while self.now() < min(end, calm_from + DONE_S):
            await asyncio.sleep(0.05)
            if self.waiting() or self.deck_busy or self.under_way():
                calm_from = self.now()

    async def run(self) -> dict:
        self.talk.post("page", send=self.emit)
        around = [
            asyncio.create_task(self.talk.run()),
            *(
                asyncio.create_task(work())
                for work in (self.deck_chat, self.player, self.microphone, self._broken)
            ),
        ]
        talking = asyncio.create_task(self._to_the_end())
        try:
            done, _ = await asyncio.wait(
                {talking, *around},
                timeout=self.case["minutes"] * 60,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                self.failed = self.failed or "the talk did not end in time"
            for task in done:
                if task.exception() is not None:
                    self.failed = self.failed or repr(task.exception())
        finally:
            try:  # one that broke never says it is over
                await asyncio.wait_for(self.talk.end("stopped"), CLOSE_S)
            except TimeoutError:
                self.failed = self.failed or "the talk did not close"
            for task in (talking, *around):
                task.cancel()
            for person in (self.owner, self.deck):
                person.close()
        return {
            "rows": self.rows,
            "sent": self.sent,
            "lost": self.lost,
            "failed": self.failed,
            "log": self.log,
        }

    async def _to_the_end(self) -> None:
        await self.owner_talks()
        await self.settle()

    async def _broken(self) -> None:
        while not self.failed:
            await asyncio.sleep(0.05)


def spoken(rows: list[dict], now: float) -> str:
    """What had been heard of these lines by ``now``."""
    parts = []
    for row in rows:
        words = row["text"]
        if row["heard"] != "whole":
            words = words[: int(((row["end"] or now) - row["at"]) * CHARS_S)] + "–"
        parts.append(words)
    return " ".join(parts)


if __name__ == "__main__":
    test_case = json.loads(Path(sys.argv[1]).read_text())
    stage = Stage(test_case, sys.argv[2], fixed="fixed" in sys.argv[3:])
    print(json.dumps(asyncio.run(stage.run()), ensure_ascii=False))
