"""The way in and out of a talk (``agentdeck.voice``, #6440): its page, one WebSocket per page,
and the ``Ports`` that connect it to the speech service, the deck's facts and its folder."""

from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import io
import json
import logging
import re
import shutil
import time
import wave
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

from .. import guess, guess_cli, meta_chat, voice_facts, voice_lines, voice_log
from ..state import HeardReply
from ..voice import chat as chats
from ..voice import mind as minds
from ..voice import requests
from ..voice.ear import RATE
from ..voice.parts import History, HistoryFailed, Reply
from ..voice.places import PLACES, Place
from ..voice.talk import Facts, SpeechFailed, Talk
from ..voice.timeline import Entry, Timeline, read_file, told
from ..voice_lines import ASK_VOICE_LINE_FI, VOICE_LINE_FI, talk_line
from .background_view import safe_words
from .deps import (
    get_config,
    get_db,
    get_state,
    get_templates,
    require_access,
    resolve_current_leg,
)
from .routes_speech import (
    DETECTOR_OPEN_TIMEOUT_S,
    WAKE_SPOKEN,
    _background,
    _forward,
    _keep_phrase,
    _mic,
    _record,
    _same_origin_socket,
    _wake_chat,
    _warm_speech,
    wake_check,
)
from .routes_works import _overview_complete

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_access)])

LANGUAGE = "fi"
WAV = {"Content-Type": "audio/wav"}
MAX_RECORD = 32_000  # bytes of sound in one record to the detector: one second
RESTARTS = 1012  # how the web server closes every line when it stops: an update of the deck
MAX_BEHIND = 400_000  # sound the detector has not taken: twelve seconds, and it is stuck
FACTS_TIMEOUT_S = 60.0
RAISED = 4.0  # how much louder a quiet phrase from across the room is made
#: What the detector must score for a name anyone may say. It is enough because speech
#: recognition must hear the name too: a clear call has scored 0.59 (#6365).
ANYONES_WAKE = 0.5
STEPS_TOLD = 8  # of the chat's newest steps, for telling what it does
BEFORE_S, BEFORE_LINES = 1800.0, 10  # what a new call is given of the one before it
CHAT_CHECK_S = 1.0  # how often a talk's place is asked whether its chat is still the same
#: What the page may tell a talk, with the fields it takes from it.
FROM_PAGE = {
    "played": {"n": int},
    "failed": {},
    "interrupts": {"on": bool},
    "mic_off": {},
    "listen": {},
    "press": {},
}

_talks: dict[str, Talk] = {}  # by place: one talk each
_starting = asyncio.Lock()
_left_running: set[asyncio.Task] = set()


def awake() -> bool:
    """Whether somebody is talking now: a new web process waits for a pause. Just after it falls
    asleep they may still be (#6587)."""
    talks = [talk for talk in _talks.values() if talk.send is not None]
    return any(not talk.ear.resting or talk.mid_phrase() for talk in talks)


def mid_phrase() -> bool:
    """Whether words said in a talk would be lost if this process stopped now (#6536)."""
    return any(talk.send is not None and talk.mid_phrase() for talk in _talks.values())


async def close_talk(place: str, reason: str) -> None:
    if (talk := _talks.get(place)) is not None:
        await talk.end(reason)


class DetectorStream:
    """The speech service's detector on one stream of sound."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    @classmethod
    async def open(cls, socket: str, far: bool = False) -> DetectorStream:
        writer = None
        try:
            async with asyncio.timeout(DETECTOR_OPEN_TIMEOUT_S):
                reader, writer = await asyncio.open_unix_connection(str(Path(socket).expanduser()))
                writer.write(
                    b"POST /listen"
                    + (b"?far=1" if far else b"")
                    + b" HTTP/1.1\r\nHost: speech\r\nConnection: Upgrade\r\n"
                    b"Upgrade: agentdeck-listen-stream\r\nContent-Length: 0\r\n\r\n"
                )
                head = await reader.readuntil(b"\r\n\r\n")
        except (OSError, EOFError, TimeoutError, ValueError) as exc:
            if writer is not None:
                writer.close()
            raise SpeechFailed(f"detector unreachable: {exc!r}") from exc
        if head.split(b" ")[1:2] != [b"101"]:
            writer.close()
            raise SpeechFailed("detector refused")
        return cls(reader, writer)

    def write(self, pcm: bytes) -> None:
        if self.writer.is_closing():
            return
        for at in range(0, len(pcm), MAX_RECORD):
            self.writer.write(_record(b"A", pcm[at : at + MAX_RECORD]))
        if self.writer.transport.get_write_buffer_size() > MAX_BEHIND:
            self.writer.transport.abort()

    async def __aiter__(self) -> AsyncIterator[list[float]]:
        try:
            while line := await self.reader.readline():
                yield json.loads(line)["p"]
        except (OSError, ValueError, KeyError) as exc:
            raise SpeechFailed(f"detector ended: {exc!r}") from exc
        finally:
            self.writer.close()

    def close(self) -> None:
        self.writer.close()


def _raised(pcm: bytes) -> bytes:
    """Up to ``RAISED`` times louder, and never past 70 % of the loudest there can be."""
    samples = array.array("h", pcm)
    peak = max(map(abs, samples), default=0)
    times = min(RAISED, 0.7 * 32767 / peak) if peak else 1.0
    if times <= 1:
        return pcm
    return array.array("h", [round(one * times) for one in samples]).tobytes()


def _wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(RATE)
        sound.writeframes(pcm)
    return out.getvalue()


def _steps(events) -> tuple[str, ...]:
    """What the chat has done since somebody wrote to it, in the words its own steps carry.
    What it wrote is none: that may be a finding which it has not ended up with."""
    steps: list[str] = []
    for event in events:
        if event.subagent or event.failed:
            continue
        if event.role == "user" and not event.queued:
            steps = []
        elif event.tool_name:
            name = event.tool_display_name or event.tool_name
            steps.append(
                safe_words(f"{name}: {event.tool_summary}" if event.tool_summary else name, name)
            )
    return tuple(steps[-STEPS_TOLD:])


class DeckPorts:
    """``voice.talk.Ports`` on this deck. ``websocket`` is the page now on the line, and stands
    in for a request in the speech routes' helpers."""

    def __init__(self, websocket: WebSocket, place: Place, chat: str = "") -> None:
        self.websocket, self.place = websocket, place
        self.merges = voice_facts.Merges()
        self.chat = chat  # the identity of the one chat it belongs to, "" for the deck chat
        self.talk = ""  # the id of the talk that goes on, and the chat the deck knows it is in
        #: From when to when no talk was on, for the updates they missed; none to look for: ().
        self.away: tuple[str, ...] = ()
        self.marked = ""
        self.logged = ""  # the chat whose log it is in, also for what is told after its end

    def begins(self, talk: str) -> None:
        """While a talk goes on the deck's own messages to its chat ask for a spoken answer, and
        a question box there is turned down, to be asked aloud."""
        self.talk = talk
        with contextlib.suppress(HistoryFailed):  # no chat yet: marked once it can be read
            self._chat_key()

    def _mark(self, key: str) -> None:
        """``key`` is the talk's chat now, "" once it is over."""
        if self.marked and self.marked != key:
            voice_lines.talk_off(self.marked, self.talk)
        if key and self.marked != key:
            voice_lines.talk_on(key, self.talk)
            _wake_chat(self.websocket, key)  # so the first request waits for no start
        self.marked = key
        self.logged = key or self.logged

    @property
    def _speech(self):
        return get_config(self.websocket).speech

    async def _ask(self, path: str, **sent) -> httpx.Response:
        try:
            return await _forward(self.websocket, path, **sent)
        except HTTPException as exc:
            raise SpeechFailed(str(exc.detail)) from exc

    async def open_detector(self) -> DetectorStream:
        return await DetectorStream.open(self._speech.socket, self.place.far)

    def _wav(self, pcm: bytes) -> bytes:
        """As speech recognition gets it; what is kept in the logs stays as it was heard."""
        return _wav(_raised(pcm) if self.place.far else pcm)

    async def hear(self, pcm: bytes) -> dict:
        ws, started = self.websocket, time.monotonic()
        path = f"/transcribe?only={LANGUAGE}"
        if self.place.owner_only:
            path += "&owner=1&mic=" + quote(_mic(ws), safe="")
        try:
            heard = (await self._ask(path, content=self._wav(pcm), headers=WAV)).json()
        except ValueError as exc:
            raise SpeechFailed(repr(exc)) from exc
        took = time.monotonic() - started
        _background(_left_running, _keep_phrase(ws, _wav(pcm), heard, LANGUAGE, took, "voice"))
        return heard

    async def called(self, pcm: bytes) -> tuple[bool, bool]:
        wav, speech = self._wav(pcm), self._speech
        anyone = not self.place.owner_only  # else the name must be in the owner's voice
        try:
            if speech.wake_socket:
                threshold = ANYONES_WAKE if anyone else None
                return await wake_check(self.websocket, self.place.wake, wav, threshold)
            reply = await self._ask(f"/transcribe?only={LANGUAGE}", content=wav, headers=WAV)
            text = str(reply.json().get("text") or "")
        except (HTTPException, ValueError, AttributeError) as exc:
            raise SpeechFailed(repr(exc)) from exc
        name = WAKE_SPOKEN[self.place.wake].search(text)
        return bool(name), bool(name and re.search(r"\w", text[name.end() :]))

    async def say(self, text: str) -> bytes:
        voice, speed = self._speech.voice_fi, self._speech.speed_fi
        wanted = {"text": text, "language": LANGUAGE, "voice": voice, "speed": speed}
        return (await self._ask("/say", json=wanted)).content

    async def facts(self) -> Facts:
        app = self.websocket.app

        async def get(path: str, **query) -> dict | None:
            try:
                reply = await deck.get(path, params=query)
                return reply.json() if reply.status_code == 200 else None
            except Exception as exc:  # noqa: BLE001 - that source is not known now
                log.info("voice: %s failed: %r", path, exc)
                return None

        def complete() -> bool:
            service = getattr(app.state, "work_overview", None)
            return bool(_overview_complete(service, getattr(service, "overview", None)))

        try:
            async with (
                asyncio.timeout(FACTS_TIMEOUT_S),
                self._deck() as deck,
            ):
                return Facts(*await voice_facts.read(get, complete, self.merges))
        except Exception:
            log.exception("voice: no facts")
            return Facts()

    def _deck(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.websocket.app)
        return httpx.AsyncClient(transport=transport, base_url="http://deck", timeout=None)

    def _chat_key(self) -> str:
        """A session key of the chat this talk is with: its own, else the deck chat."""
        ws = self.websocket
        state = get_state(ws)
        if not self.chat:
            key = meta_chat.deck_chat_session_key(state, get_db(ws))
        else:
            chats = state.chat_snapshot()
            identity = state.chat_identity_key
            keys = (k for k in list(state.sessions) if identity(k, chats) == self.chat)
            key = next(keys, None)
        if key is None:
            raise HistoryFailed("no such chat")
        if self.talk:
            self._mark(key)
        return key

    async def history(self) -> History:
        try:
            key = self._chat_key()
            account, session, provider = resolve_current_leg(self.websocket, key)

            def stands() -> tuple | None:
                try:
                    _, now, _ = resolve_current_leg(self.websocket, key)
                    stat = provider._transcript_path(account, session).stat()
                except (HTTPException, AttributeError, OSError):
                    return None
                return now.key, stat.st_size, stat.st_mtime_ns

            before = stands()
            detail = await provider.load_transcript(account, session)
        except Exception as exc:  # noqa: BLE001 - whatever it was, it cannot be read now
            raise HistoryFailed(repr(exc)) from exc
        said = [
            event
            for event in detail.events
            if event.role in ("user", "assistant") and not event.subagent and event.text
        ]
        if not detail.total_events and not self.chat:
            raise HistoryFailed("no transcript")
        working = session.thinking or session.state_unknown
        after = [*(event.role for event in said[1:]), None if working else "user"]
        return History(
            leg=session.key,
            replies=tuple(
                Reply(
                    event.seq,
                    event.ts.isoformat() if event.ts else "",
                    event.text,
                    final=follower == "user",
                )
                for event, follower in zip(said, after, strict=False)
                if event.role == "assistant" and not event.failed
            ),
            newest_is_reply=bool(said) and said[-1].role == "assistant" and not said[-1].failed,
            working=working,
            written=tuple((e.seq, e.text) for e in said if e.role == "user"),
            steps=_steps(detail.events),
            unchanged=lambda: before is not None and stands() == before,
        )

    async def check(self, text: str) -> str:
        # It thinks before it answers, whatever it is told: low effort cuts a third (#7079).
        return await self._once(chats.CHECK_PROMPT, text, chats.CHECK_S, "--effort", "low")

    async def finnish(self, text: str) -> str:
        return await self._once(chats.FINNISH_PROMPT, text, chats.FINNISH_S)

    async def _once(self, prompt: str, text: str, within: float, *flags: str) -> str:
        """A process of its own for each text: one that is asked again begins to chat."""
        app = self.websocket.app
        mind = minds.Mind(lambda: _start_mind(app, prompt, *flags))
        try:
            return await minds.whole(mind.ask(minds.Ask(text)), within)
        finally:
            _background(_left_running, mind.close())

    async def send(self, send_id, words, note, heard, unchanged, mine) -> tuple[str, str]:
        """The owner's words through the message form, as its page posts them, with that form's
        own checks for merges and answers."""
        line = VOICE_LINE_FI if self.chat else ASK_VOICE_LINE_FI
        text = f"{words}\n\n{talk_line(note)}\n\n{line}"
        kept = HeardReply(*heard) if heard is not None else None
        result = await self._post(send_id, text, kept, unchanged, mine, {"HX-Request": "true"})
        self.record({"sent_for": send_id, "sent": words, "how": result[0], "why": result[1]})
        return result

    async def follow(self, send_id, text, mine) -> tuple[str, str]:
        """The same way, but without the mark of a person's words."""
        result = await self._post(send_id, text, None, lambda: False, mine, {})
        words = text.partition("\n\n")[0]
        self.record({"follow": send_id, "sent": words, "how": result[0], "why": result[1]})
        return result

    def _missed(self, key: str) -> None:
        """Works' updates that came while no talk was on ride once on the talk's first message,
        as a deck note (#6502): nothing read them aloud, and a fresh leg does not know them."""
        pending = getattr(self.websocket.app.state, "pending_events", None)
        if self.chat or not self.away or pending is None:
            return
        ids = pending.chats_of(key)
        db = get_db(self.websocket)
        found = db.work_notices_between(ids, *self.away, chats.MISSED_KEPT)
        if found:
            pending.add(ids[0], f"talk-missed:{self.talk}", chats.missed(found))

    async def _post(self, send_id, text, heard, unchanged, mine, mark) -> tuple[str, str]:
        """It goes to its end though the talk ends meanwhile: half a send is one nobody knows
        the fate of."""

        async def post() -> tuple[str, str]:
            state = get_state(self.websocket)
            try:
                key = self._chat_key()
            except HistoryFailed as exc:
                return "refused", str(exc)
            path = f"/sessions/{quote(key, safe='')}/inject"
            try:
                await asyncio.to_thread(self._missed, key)
            except Exception:  # an update never stops their words
                log.exception("voice: missed updates not added")
            state.voice_send_begins(send_id, heard, unchanged, mine)
            try:
                async with self._deck() as deck:
                    reply = await deck.post(
                        path,
                        data={"message": text},
                        headers={**mark, "x-agentdeck-action-id": send_id},
                    )
            except Exception as exc:  # noqa: BLE001 - it may or may not have been taken
                log.warning("voice: a message's fate is unknown: %r", exc)
                return "unknown", repr(exc)
            finally:
                state.voice_send_ended(send_id)
            if reply.is_success:
                return "sent", ""
            why = " ".join(re.sub(r"<[^>]+>", " ", reply.text).split())[:300]
            return ("refused" if 400 <= reply.status_code < 500 else "unknown"), why

        sending = asyncio.ensure_future(post())
        _left_running.add(sending)
        sending.add_done_callback(_left_running.discard)
        return await asyncio.shield(sending)

    def record(self, line: dict) -> None:
        folder, key = get_config(self.websocket).voice.state_path, self.logged or self.place.key
        _background(_left_running, asyncio.to_thread(voice_log.save, folder, key, line))

    def closed(self, talk: Talk) -> None:
        self._mark("")
        self.talk = ""  # what is still on its way does not mark it again
        if _talks.get(self.place.key) is talk:
            del _talks[self.place.key]


async def _start_mind(app, prompt: str, *flags: str) -> asyncio.subprocess.Process | None:
    binary = shutil.which("claude")
    account = guess.account_with_room(app)
    if binary is None or account is None:
        log.info("voice: no Claude to talk with")
        return None
    try:
        return await asyncio.create_subprocess_exec(
            *minds.command(binary, prompt),
            *flags,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd="/",
            env={**guess_cli._guess_env(account), "MAX_THINKING_TOKENS": "0"},
            limit=4 * 1024 * 1024,
        )
    except OSError as exc:
        log.info("voice: the quick model did not start: %s", exc)
        return None


def _away(kept: dict, now: str) -> list[str]:
    """From the last reply read aloud in the talk ``kept`` until ``now`` (#6502). A talk that sent
    nothing, or was left before any reply was read, told nothing of what was missed before it, so
    that is still to be told. No reply was read while ``upto`` names no leg."""
    state = kept.get("state") or {}
    sent = any(
        e.get("kind") in ("request", "batch") and e.get("state") == "sent" for e in kept["entries"]
    )
    leg, _seq, since = state.get("upto") or ["", -1, ""]
    if state.get("away") and not (sent and leg):
        since = state["away"][0]
    return [since, now] if since else []


def _before(kept: dict, speaker: str) -> list[str]:
    """The last lines of the talk ``kept`` for the helper of a new one, when it ended just now:
    a call that fell or was ended by accident goes on in the next (#6527)."""
    said = [e for e in kept["entries"] if e.get("kind") in ("heard", "said") and e.get("text")]
    if not said or time.time() - said[-1].get("at", 0) > BEFORE_S:
        return []
    lines = [told(Entry(**e), speaker) for e in said[-BEFORE_LINES:]]
    return ["(The call before this one:)", *lines, "(That call ended, and this one began:)"]


async def _talk(websocket: WebSocket, place: Place, chat: str) -> Talk | None:
    """The talk this page goes on with or starts; None when another page has it.

    ``?resume=`` names the talk the page had: a page that reconnects by itself never takes the
    talk from another. Without it somebody tapped, or a page that starts by itself says so
    with ``?auto=1`` and takes no talk that has a page. ``?again=1`` asks for a new talk in
    place of ``resume``, after it fell. A talk that belongs to another chat than ``chat`` is
    over: nothing said in it goes on."""
    resume, again, auto = (
        websocket.query_params.get(name, "") for name in ("resume", "again", "auto")
    )
    async with _starting:
        running = _talks.get(place.key)
        if running is not None and running.closed:
            await running.over.wait()
            running = None
        if running is not None and running.chat != chat:
            await running.end("changed")
            running = None
        if running is not None and auto and resume != running.timeline.id and running.send:
            return None
        if running is not None and resume == running.timeline.id and not again:
            running.ports.websocket = websocket
            return running
        path = get_config(websocket).voice.state_path / f"{place.key}.json"
        kept = await asyncio.to_thread(read_file, path)
        if kept is not None and ((kept.get("state") or {}).get("chat") or "") != chat:
            kept = None
        if resume and kept is not None and kept["id"] != resume:
            return None
        if running is not None:
            running.timeline.taken = True  # what it still does is not written over the new one
            await running.end("taken")
        goes_on = bool(resume) and not again
        timeline = Timeline(path, kept if goes_on else None)
        if kept is not None and not goes_on:
            timeline.state["tell"] = requests.left(kept)
            timeline.state["away"] = _away(kept, timeline.now())
            if place.checked:
                timeline.state["before"] = _before(kept, place.speaker)
        timeline.state["chat"] = chat
        timeline.claim()  # in a folder that cannot be written they still talk
        app = websocket.app
        mind = minds.Mind(lambda: _start_mind(app, place.prompt))
        ports = DeckPorts(websocket, place, chat)
        ports.away = tuple(timeline.state.get("away") or ())
        parts = [
            requests.Requests(ports, place.pauses),
            chats.Chat(ports, place.checked),
        ]
        talk = _talks[place.key] = Talk(place, ports, timeline, mind, parts)
        ports.begins(timeline.id)
        _background(_left_running, talk.run())
        _background(_left_running, mind.warm())
        _background(_left_running, _warm_speech(get_config(websocket).speech.socket))
        return talk


@router.get("/voice", response_class=HTMLResponse)
async def voice_page(request: Request) -> HTMLResponse:
    """A talk with the deck on a page of its own."""
    return get_templates(request).TemplateResponse(
        request,
        "voice.html",
        {"speech": bool(get_config(request).speech.socket)},
    )


@router.get("/sessions/{session_key}/voice-log", response_class=HTMLResponse)
async def voice_log_page(request: Request, session_key: str) -> HTMLResponse:
    """What was said by voice in the chat, in every session of it (#3475)."""
    keys = (*get_state(request).chat_session_keys(session_key), session_key)
    lines = await asyncio.to_thread(voice_log.saved, get_config(request).voice.state_path, keys)
    return get_templates(request).TemplateResponse(
        request, "voice_log.html", {"session_key": session_key, "lines": lines}
    )


@router.websocket("/api/voice/live")
async def live(websocket: WebSocket) -> None:
    """A talk with ``?place=`` (the deck by default). ``?mic=`` names the microphone.

    The page sends 16 kHz 16-bit mono sound as binary messages, and as text ``{"type"}`` of
    ``FROM_PAGE`` or ``end`` (``tapped``: by them, not by the page itself). It gets
    ``started`` (``id`` to resume with), ``listening``,
    ``say`` (``n``, ``text``, ``wav`` in base64), ``stop``, ``hearing`` (``on``, ``duck``),
    ``you`` (``text``, all that is not answered yet, and ``n``, its first phrase), ``status``
    (``no_words``, ``other_voice``, ``nothing``, ``sent``, ``not_sent``), ``resting`` and
    ``awake`` (``beep``), and last ``ended`` (``reason``) or ``fallback`` (it cannot go on)."""
    if not _same_origin_socket(websocket):
        await websocket.close(code=1008)
        return
    place = PLACES.get(websocket.query_params.get("place", "deck"))
    await websocket.accept()
    if place is None:
        await _last_word(websocket, "ended", "no such place")
        return
    await serve(websocket, place)


async def serve(
    websocket: WebSocket, place: Place, chat_now: Callable[[], str | None] = str
) -> None:
    """Run a talk for the page on ``websocket``, which is accepted already. ``chat_now``
    names the place's chat where that can change; None while there is none."""
    if not get_config(websocket).speech.socket:
        await _last_word(websocket, "fallback", "speech: not set up")
        return
    if (chat := chat_now()) is None:
        await _last_word(websocket, "ended", "no chat")
        return
    talk = await _talk(websocket, place, chat)
    if talk is None:
        await _last_word(websocket, "ended", "taken")
        return
    outbox: asyncio.Queue[dict] = asyncio.Queue()
    send = outbox.put_nowait
    talk.post("page", send=send)
    writer = asyncio.create_task(_write(websocket, outbox))
    watcher = asyncio.create_task(_watch_chat(talk, chat_now))
    update = False
    try:
        update = await _read(websocket, talk, writer)
    finally:
        talk.post("gone", send=send, update=update)
        writer.cancel()
        watcher.cancel()


async def _watch_chat(talk: Talk, chat_now: Callable[[], str | None]) -> None:
    while chat_now() in (talk.chat, None):
        await asyncio.sleep(CHAT_CHECK_S)
    talk.post("close", reason="changed")


async def _read(websocket: WebSocket, talk: Talk, writer: asyncio.Task) -> bool:
    """What the page sends, until it leaves or has got its last word. Whether this process
    stops, which cut it off."""
    while True:
        receive = asyncio.ensure_future(websocket.receive())
        await asyncio.wait({receive, writer}, return_when=asyncio.FIRST_COMPLETED)
        if not receive.done():
            receive.cancel()
            with contextlib.suppress(Exception):
                await websocket.close()
            return False
        try:
            message = receive.result()
        except (WebSocketDisconnect, RuntimeError):
            return False
        if message["type"] == "websocket.disconnect":
            return message.get("code") == RESTARTS
        if sound := message.get("bytes"):
            talk.post("sound", pcm=sound)
            continue
        try:
            told = json.loads(message.get("text") or "")
            kind = told["type"]
            if kind == "end":
                talk.post("close", reason="stopped", by_them=told.get("tapped") is True)
            else:
                fields = {name: type_(told[name]) for name, type_ in FROM_PAGE[kind].items()}
                talk.post(kind, **fields)
        except (ValueError, KeyError, TypeError):
            log.info("voice: a message from the page makes no sense")


async def _write(websocket: WebSocket, outbox: asyncio.Queue[dict]) -> None:
    with contextlib.suppress(WebSocketDisconnect, RuntimeError, OSError):
        while True:
            message = await outbox.get()
            if "wav" in message:
                message = {**message, "wav": base64.b64encode(message["wav"]).decode()}
            await websocket.send_text(json.dumps(message, ensure_ascii=False))
            if message["type"] in ("ended", "fallback"):
                return


async def _last_word(websocket: WebSocket, kind: str, reason: str) -> None:
    with contextlib.suppress(WebSocketDisconnect, RuntimeError):
        await websocket.send_text(json.dumps({"type": kind, "reason": reason, "text": ""}))
        await websocket.close()
