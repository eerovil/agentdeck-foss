"""The quick model that answers aloud: one kept-open Claude process with no tools, what it is
told, and how its answer is read, sentence by sentence as it is written."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

SILENT_S = 10.0  # this long without a whole sentence, and it does not answer
DRAIN_S = 3.0  # an interrupted answer that has not ended by then costs the process
NOT_KNOWN = "[FACTS]\nEvery kind of fact: NOT KNOWN now."


class MindFailed(Exception):
    """The quick model did not answer."""


@dataclass(frozen=True)
class Ask:
    words: str  # the owner's, unanswered
    notes: tuple[str, ...] = ()
    so_far: tuple[str, ...] = ()  # the talk's last lines, for a process that knows nothing
    facts: tuple[str, ...] | None = None  # None: this place has none


@dataclass(frozen=True)
class Sentence:
    text: str


@dataclass(frozen=True)
class Wish:
    """What they want done, in the model's words."""

    text: str


def command(binary: str, prompt: str) -> list[str]:
    return [
        binary, "-p", "--model", "sonnet", "--system-prompt", prompt,
        "--tools", "", "--strict-mcp-config", "--setting-sources", "",
        "--disable-slash-commands", "--no-session-persistence",
        "--input-format", "stream-json", "--output-format", "stream-json",
        "--include-partial-messages", "--verbose",
    ]  # fmt: skip


def pieces(buffer: str, end: bool = False) -> tuple[list[Sentence | Wish], str]:
    """The whole sentences in ``buffer``, and what is left of it. Three dots are no answer."""
    found: list[Sentence | Wish] = []
    while buffer := buffer.lstrip():
        stop = re.search(r"\n" if buffer.startswith(">") else r"(?<=[.!?…:])\s+", buffer)
        if stop is None and not end:
            break
        text, buffer = (buffer[: stop.start()], buffer[stop.end() :]) if stop else (buffer, "")
        if text.startswith(">"):
            if wish := " ".join(text.lstrip(">").split()):
                found.append(Wish(wish))
        elif re.search(r"\w", text):
            found.append(Sentence(" ".join(text.split())))
    return found, buffer


async def whole(answer: AsyncIterator[Sentence | Wish], within: float) -> str:
    """The answer, without its SAY: when only that is late: what comes before it is whole."""
    said: list[str] = []
    try:
        async with asyncio.timeout(within):
            async for piece in answer:
                said.append(piece.text)
    except TimeoutError:
        verdicts, late, _ = " ".join(said).partition("SAY:")
        if not late:
            raise
        return verdicts
    return " ".join(said)


class Mind:
    """One question at a time; the next one waits until the one before has ended."""

    def __init__(self, start: Callable[[], Awaitable[asyncio.subprocess.Process | None]]) -> None:
        self._start = start
        self._proc: asyncio.subprocess.Process | None = None
        self._broken = False
        self._told: frozenset[str] | None = None  # the facts this process holds
        self._one = asyncio.Lock()
        self._asked = self._stale = 0
        self._answering = False
        self._drain: asyncio.TimerHandle | None = None

    async def warm(self) -> None:
        async with self._one:
            with contextlib.suppress(MindFailed):  # the next question tries again
                await self._up()

    async def _up(self) -> bool:
        """The process is there; True when it is a new one."""
        if self._proc is not None and not self._broken and self._proc.returncode is None:
            return False
        await self._end()
        self._proc = await self._start()
        self._broken, self._told = False, None
        if self._proc is None:
            raise MindFailed("could not start")
        return True

    async def ask(self, ask: Ask) -> AsyncIterator[Sentence | Wish]:
        self._asked += 1
        mine = self._asked
        async with self._one:
            if mine <= self._stale:
                return
            await self._up()
            message = self._message(ask)
            if mine <= self._stale:
                return
            self._answering = True
            try:
                async for piece in self._answer(message):
                    if mine > self._stale:
                        yield piece
            except (OSError, ValueError, TimeoutError) as exc:
                self._kill()
                raise MindFailed(repr(exc)) from exc
            finally:
                self._answering = False
                if self._drain is not None:
                    self._drain.cancel()
                    self._drain = None

    def _message(self, ask: Ask) -> str:
        parts = []
        if self._told is None:
            if ask.so_far:
                parts.append("[The conversation so far]\n" + "\n".join(ask.so_far))
        if ask.facts is not None:
            parts.append(self._facts(ask.facts))
        self._told = frozenset(ask.facts or ())
        parts += [f"[{note}]" for note in ask.notes]
        parts.append(ask.words)
        return "\n\n".join(part for part in parts if part)

    def _facts(self, facts: tuple[str, ...]) -> str:
        """All of them the first time, and then what changed."""
        if not facts:
            return NOT_KNOWN
        if not self._told:
            return "[FACTS]\n" + "\n".join(facts)
        gone = [line for line in sorted(self._told) if line not in facts]
        new = [line for line in facts if line not in self._told]
        parts = ["[FACTS no longer true]\n" + "\n".join(gone)] if gone else []
        return "\n\n".join([*parts, "[FACTS, new]\n" + "\n".join(new)] if new else parts)

    async def _answer(self, message: str) -> AsyncIterator[Sentence | Wish]:
        proc, buffer = self._proc, ""
        line = {"type": "user", "message": {"role": "user", "content": message}}
        proc.stdin.write((json.dumps(line) + "\n").encode())
        limit = time.monotonic() + SILENT_S
        await asyncio.wait_for(proc.stdin.drain(), SILENT_S)
        while True:
            # From one whole sentence to the next, whatever else comes in between.
            async with asyncio.timeout(limit - time.monotonic()):
                raw = await proc.stdout.readline()
            if not raw:
                self._broken = True
                raise MindFailed("it stopped")
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            ended = event.get("type") == "result"
            if ended and event.get("is_error") and self._drain is None:
                raise MindFailed(str(event.get("result"))[:200])
            inner = event.get("event") or {}
            if inner.get("type") == "content_block_delta":
                buffer += inner["delta"].get("text") or ""
            found, buffer = pieces(buffer, end=ended)
            for piece in found:
                yield piece
                limit = time.monotonic() + SILENT_S
            if ended:
                return

    def interrupt(self) -> None:
        """Nothing more is wanted of what was asked so far. The answer is read to its end, so
        that the next one is not taken for it."""
        self._stale = self._asked
        if not self._answering or self._drain is not None:
            return
        line = {
            "type": "control_request",
            "request_id": uuid.uuid4().hex,
            "request": {"subtype": "interrupt"},
        }
        with contextlib.suppress(OSError, RuntimeError):
            self._proc.stdin.write((json.dumps(line) + "\n").encode())
        self._drain = asyncio.get_running_loop().call_later(DRAIN_S, self._kill)

    def _kill(self) -> None:
        self._broken = True
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.kill()

    async def _end(self) -> None:
        self._kill()
        proc, self._proc = self._proc, None
        if proc is not None:
            await proc.wait()

    async def close(self) -> None:
        """Let the process go; the next question starts a new one."""
        self.interrupt()
        self._kill()
        async with self._one:
            await self._end()
