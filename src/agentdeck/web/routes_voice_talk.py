"""The live voice conversation's way in and out (#5767): one WebSocket per page, and the
``Ports`` that let ``voice_talk.Conversation`` hear, speak, read the deck chat and send to it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect

from .. import guess, guess_cli, meta_chat, voice_facts, voice_helper, voice_talk
from ..state import HeardReply
from ..voice_talk import Conversation, History, HistoryFailed, Reply, SpeechFailed
from .deps import get_config, get_db, get_state, require_access, resolve_current_leg
from .routes_speech import (
    DETECTOR_OPEN_TIMEOUT_S,
    NEAR_MISS,
    WAKE_SPOKEN,
    WAKE_WORDS,
    _background,
    _forward,
    _keep_phrase,
    _log_wake,
    _mic,
    _owner_only,
    _record,
    _same_origin_socket,
    _stt_warming,
    _wake_chat,
    _wake_check,
    _warm_speech,
)
from .routes_works import _overview_complete

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_access)])

LANGUAGE = "fi"
# The kitchen's "Alexa" needs only this from the detector, as speech recognition must hear
# the name too: a clear call scored 0.59, under the 0.9 of a word trusted on its score
# (#6365). Of 34 kept sounds from 0.5 up, two were then heard as it.
FAMILY_WAKE = 0.5
STORE_DIR = Path("~/.local/share/agentdeck/voice-talk")
LISTEN_UPGRADE = "agentdeck-listen-stream"
MAX_RECORD_BYTES = 32_000  # a second of sound, under the speech service's own limit
MAX_BEHIND_BYTES = 400_000  # sound the detector has not taken: twelve seconds
# No answer in this long and it is told as uncertain; the request is left to its end.
FACTS_TIMEOUT_S = 60.0

#: The conversation in memory of each deck chat, by the chat's identity.
_talks: dict[str, Conversation] = {}
#: Message posts that got no answer in time, left running.
_posts: set[asyncio.Task] = set()


def awake() -> bool:
    """Whether somebody talks with the deck now, so that a new web process waits for a pause
    before it takes over (#6103). A resting conversation comes back without a sound."""
    return any(talk.emit is not None and not talk.resting for talk in _talks.values())


def _log_return(log_file: Path, conversation: Conversation, why: str, away_ms: str) -> None:
    """A line came back: why the page lost the one before, kept where the journal's few days
    do not end it (#6103). ``why`` is the socket's close code: 1012 is this deck restarting,
    1006 the network."""
    line = {
        "at": time.time(),
        "id": conversation.id,
        "why": why[:20] or "page load",
        "away_ms": int(away_ms) if away_ms.isdecimal() else None,
        "resting": conversation.resting,
    }
    with contextlib.suppress(OSError), log_file.open("a", encoding="utf-8") as out:
        out.write(json.dumps(line) + "\n")


class SpeechEar:
    """The speech service's detector on one stream of sound."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    @classmethod
    async def open(cls, socket: str) -> SpeechEar:
        if not socket:
            raise SpeechFailed("no speech service configured")
        writer = None
        try:
            async with asyncio.timeout(DETECTOR_OPEN_TIMEOUT_S):
                reader, writer = await asyncio.open_unix_connection(str(Path(socket).expanduser()))
                writer.write(
                    f"POST /listen HTTP/1.1\r\nHost: speech\r\nUpgrade: {LISTEN_UPGRADE}\r\n"
                    "Connection: Upgrade\r\nContent-Length: 0\r\n\r\n".encode()
                )
                status = await reader.readline()
                while await reader.readline() not in (b"\r\n", b"\n", b""):
                    pass
        except (OSError, TimeoutError, ValueError) as exc:
            if writer is not None:
                writer.close()
            raise SpeechFailed(f"detector unreachable: {exc!r}") from exc
        if status.split(b" ")[1:2] != [b"101"]:
            writer.close()
            raise SpeechFailed("detector refused")
        return cls(reader, writer)

    def write(self, pcm: bytes) -> None:
        if self.writer.is_closing():
            return
        for at in range(0, len(pcm), MAX_RECORD_BYTES):
            self.writer.write(_record(b"A", pcm[at : at + MAX_RECORD_BYTES]))
        if self.writer.transport.get_write_buffer_size() > MAX_BEHIND_BYTES:
            self.writer.transport.abort()  # the reading side sees it end

    async def __aiter__(self) -> AsyncIterator[list[float]]:
        try:
            while line := await self.reader.readline():
                yield json.loads(line)["p"]
        except (OSError, ValueError, KeyError) as exc:
            raise SpeechFailed(f"detector stream ended: {exc!r}") from exc
        finally:
            self.writer.close()

    def close(self) -> None:
        self.writer.close()


class DeckPorts:
    """``voice_talk.Ports`` on this deck. ``websocket`` is the page now on the line: its
    query names the microphone, and it stands in for a request in the routes' helpers."""

    def __init__(self, websocket: WebSocket, key: str, chat: str) -> None:
        self.websocket, self.key, self.chat = websocket, key, chat
        self.app = websocket.app
        self.family_current: Callable[[], bool] | None = None
        self.merges = voice_facts.Merges()

    async def open_ear(self) -> SpeechEar:
        return await SpeechEar.open(get_config(self.websocket).speech.socket)

    async def hear(self, wav: bytes) -> dict:
        if not self.current():
            raise SpeechFailed("Chat changed")
        ws, path = self.websocket, f"/transcribe?only={LANGUAGE}"
        if not self.family_current and _owner_only(ws, "voice"):
            path += "&owner=1&mic=" + quote(_mic(ws), safe="")
        started = time.monotonic()
        try:
            reply = await _forward(ws, path, content=wav, headers={"Content-Type": "audio/wav"})
            heard = reply.json()
        except (HTTPException, ValueError) as exc:
            raise SpeechFailed(repr(exc)) from exc
        took = time.monotonic() - started
        _background(_posts, _keep_phrase(ws, wav, heard, LANGUAGE, took, "voice"))
        if not self.current():
            raise SpeechFailed("Chat changed")
        return heard

    async def called(self, wav: bytes) -> tuple[bool, bool]:
        """Whether "Hey Jarvis" is in a phrase, and whether speech goes on after it, as voice
        mode finds it on this host."""
        ws, speech = self.websocket, get_config(self.websocket).speech
        family = bool(self.family_current)
        word, started = ("alexa" if self.family_current else WAKE_WORDS[0]), time.monotonic()
        try:
            if speech.wake == "detector" and speech.wake_socket:
                # The family's is anyone's voice, so no words are heard with the owner
                # check here: ``window`` confirms the name alone.
                result, confirm = await _wake_check(
                    ws, word, wav, window=family, threshold=FAMILY_WAKE if family else None
                )
                # Checked twice a second while they speak: only a near one is logged.
                if not family or result["score"] > NEAR_MISS:
                    phrase = uuid.uuid4().hex
                    _background(
                        _posts,
                        _log_wake(ws, phrase, "detector", word, wav, started, result, confirm),
                    )
                return result["woken"], result["speech_after"]
            path = f"/transcribe?only={LANGUAGE}"
            reply = await _forward(ws, path, content=wav, headers={"Content-Type": "audio/wav"})
            text = str(reply.json().get("text") or "")
        except (HTTPException, ValueError, AttributeError) as exc:
            raise SpeechFailed(repr(exc)) from exc
        found = WAKE_SPOKEN[word].search(text)
        return bool(found), bool(found and re.search(r"\w", text[found.end() :]))

    async def say(self, text: str) -> bytes:
        if not self.current():
            raise SpeechFailed("Chat changed")
        speech = get_config(self.websocket).speech
        wanted = {
            "text": text,
            "language": LANGUAGE,
            "voice": getattr(speech, f"voice_{LANGUAGE}"),
            "speed": getattr(speech, f"speed_{LANGUAGE}"),
        }
        try:
            return (await _forward(self.websocket, "/say", json=wanted)).content
        except HTTPException as exc:
            raise SpeechFailed(str(exc.detail)) from exc

    def current(self) -> bool:
        return self.family_current is None or self.family_current()

    async def history(self) -> History:
        if not self.current():
            raise HistoryFailed("Chat changed")
        try:
            account, session, provider = resolve_current_leg(self.websocket, self.key)
            before = self._stands()
            detail = await provider.load_transcript(account, session)
            if not self.current():
                raise HistoryFailed("Chat changed")
        except Exception as exc:  # noqa: BLE001 - any failure is "cannot be read now"
            raise HistoryFailed(repr(exc)) from exc
        said = [
            event
            for event in detail.events
            if event.role in ("user", "assistant") and not event.subagent and event.text
        ]
        if not detail.total_events and not self.family_current:
            raise HistoryFailed("no transcript")
        last = None if session.thinking else "user"  # what follows the chat's last message
        followers = [*(event.role for event in said[1:]), last]
        return History(
            leg=session.key,
            replies=tuple(
                Reply(
                    event.seq,
                    event.ts.isoformat() if event.ts else "",
                    event.text,
                    final=follower == "user",
                )
                for event, follower in zip(said, followers, strict=False)
                if event.role == "assistant" and not event.failed
            ),
            newest_is_reply=bool(said) and said[-1].role == "assistant" and not said[-1].failed,
            unchanged=lambda: before is not None and self._stands() == before,
            working=bool(session.thinking),
        )

    def _stands(self) -> tuple | None:
        """The chat's working leg and its transcript's size and time of change now."""
        try:
            account, session, provider = resolve_current_leg(self.websocket, self.key)
            stat = provider._transcript_path(account, session).stat()
        except (HTTPException, AttributeError, OSError):
            return None
        return session.key, stat.st_size, stat.st_mtime_ns

    async def facts(self) -> voice_facts.Facts:
        if self.family_current:
            return voice_facts.Facts()
        try:
            async with asyncio.timeout(FACTS_TIMEOUT_S), self._deck() as deck:

                async def get(path: str, **query) -> dict | None:
                    try:
                        reply = await deck.get(path, params=query)
                        return reply.json() if reply.status_code == 200 else None
                    except Exception as exc:  # noqa: BLE001 - that source is not known now
                        log.info("voice conversation: %s failed: %r", path, exc)
                        return None

                return await voice_facts.read(get, self._works_complete, self.merges)
        except Exception:
            log.exception("voice conversation: no facts")
            return voice_facts.Facts()

    def _works_complete(self) -> bool:
        service = getattr(self.app.state, "work_overview", None)
        overview = getattr(service, "overview", None)
        return bool(_overview_complete(service, overview))

    async def send(
        self,
        send_id: str,
        text: str,
        heard: HeardReply | None,
        unchanged: Callable[[], bool],
        mine: Callable[[], bool],
    ) -> tuple[str, str]:
        """The owner's words to the deck chat's own message form, as its page posts them;
        returns once the form has answered, however long that takes."""
        return await self._post(send_id, text, heard, unchanged, mine, theirs=True)

    async def follow(self, send_id: str, text: str, mine: Callable[[], bool]) -> tuple[str, str]:
        """Lines of the conversation for the deck chat to follow (#5905): through the same
        form, but without the mark that makes a message a person's words."""
        return await self._post(send_id, text, None, lambda: True, mine, theirs=False)

    async def _post(
        self,
        send_id: str,
        text: str,
        heard: HeardReply | None,
        unchanged: Callable[[], bool],
        mine: Callable[[], bool],
        *,
        theirs: bool,
    ) -> tuple[str, str]:
        state = get_state(self.websocket)
        if not self.current():
            return "refused", "Chat changed"
        state.voice_send_begins(send_id, heard, unchanged, lambda: self.current() and mine())
        mark = {"HX-Request": "true"} if theirs else {}
        try:
            async with self._deck() as deck:
                reply = await deck.post(
                    f"/sessions/{quote(self.key, safe='')}/inject",
                    data={"message": text},
                    headers={**mark, "x-agentdeck-action-id": send_id},
                )
        except Exception as exc:  # noqa: BLE001 - it may or may not have been taken
            log.warning("voice conversation: a message's fate is unknown: %r", exc)
            return "unknown", repr(exc)
        finally:
            state.voice_send_ended(send_id)
        if reply.is_success:
            how = "conversation" if theirs else "follow"
            try:
                await voice_helper.sent(self.key, send_id, text.partition("\n\n")[0], how)
            except Exception:
                log.exception("voice conversation: a sent message is not in the voice log")
            return "sent", ""
        if 400 <= reply.status_code < 500:
            return "refused", _detail(reply)
        return "unknown", f"status {reply.status_code}"

    def record(self, line: dict) -> None:
        kept = {
            "at": time.time(),
            "aloud": [],
            "outcome": voice_helper.ANSWERED,
            **line,
        }
        _background(_posts, asyncio.to_thread(voice_helper._save, self.key, kept))

    def note(self, what: str) -> None:
        """How the listening went, in the voice log: see ``voice_log.html``."""
        row = {"what": what, "at": time.time() * 1000, "source": "conversation"}
        _background(_posts, voice_helper.pressed(self.key, [row]))

    def dropped(self, request_id: str, words: str, why: str) -> None:
        _background(_posts, voice_helper.dropped(self.key, request_id, words, why))

    def closed(self, conversation: Conversation) -> None:
        if _talks.get(self.chat) is conversation:
            del _talks[self.chat]
        voice_helper.talk_off(self.key, conversation.id)

    def _deck(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app)
        return httpx.AsyncClient(transport=transport, base_url="http://deck", timeout=None)


def _detail(reply: httpx.Response) -> str:
    try:
        return str(reply.json().get("detail") or "")[:300]
    except (ValueError, AttributeError):
        return re.sub(r"<[^>]+>", " ", reply.text)[:300].strip()


async def _start_talker(app, *, family=False) -> asyncio.subprocess.Process | None:
    binary = shutil.which("claude")
    account = guess.guess_account(app.state.accounts, app.state.app_state.usage)
    if binary is None or account is None:
        log.info("voice conversation: no Claude to talk with")
        return None
    try:
        return await asyncio.create_subprocess_exec(
            *voice_talk.talker_command(binary, family=family),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd="/",
            env={**guess_cli._guess_env(account), "MAX_THINKING_TOKENS": "0"},
            limit=4 * 1024 * 1024,
        )
    except OSError as exc:
        log.info("voice conversation: the talker did not start: %s", exc)
        return None


async def _conversation(
    websocket: WebSocket, key: str, resume: str, family_current: Callable[[], bool] | None = None
) -> Conversation | None:
    """The conversation this page goes on with or starts; None when ``resume`` names one
    that another page has taken over since."""
    chat = get_state(websocket).chat_identity_key(key)
    if family_current:
        chat = "family:" + chat
    running = _talks.get(chat)
    if (
        running is not None
        and resume
        and running.id == resume
        and (not family_current or running.ports.key == key)
    ):
        running.ports.websocket = websocket
        running.ports.family_current = family_current
        return running
    store = voice_talk.Store(STORE_DIR.expanduser() / f"{quote(chat, safe='')}.json")
    kept = await asyncio.to_thread(store.read)
    if resume and kept is not None and kept["id"] != resume:
        return None
    if family_current and not family_current():
        return None
    if running is not None:
        await running.close("taken")
    ports = DeckPorts(websocket, key, chat)
    ports.family_current = family_current
    talker = voice_talk.Talker(
        lambda: (
            _start_talker(websocket.app, family=True)
            if family_current
            else _start_talker(websocket.app)
        )
    )
    goes_on = bool(resume) and kept is not None
    conversation = Conversation(
        ports,
        store,
        talker,
        kept=kept if goes_on else None,
        left=None if goes_on else kept,
        family_name=WAKE_SPOKEN["alexa"] if family_current else None,
    )
    older = _talks.get(chat)
    _talks[chat] = conversation
    if older is not None and older is not running:
        await older.close("taken")  # two pages started in the same moment: the later one
    voice_helper.talk_on(key, conversation.id)
    conversation.start()
    _background(_stt_warming, _warm_speech(get_config(websocket).speech.socket))
    _wake_chat(websocket, key)
    return conversation


@router.websocket("/api/voice/talk")
async def talk(websocket: WebSocket) -> None:
    """A live voice conversation with the deck chat ``?session=`` (#5767).

    ``?resume=`` the id of the conversation the page had, ``?lost=`` why it lost the line
    before and ``?away=`` for how many ms, ``?mic=`` its microphone. The page
    sends 16 kHz 16-bit mono sound as binary messages, and as text ``{"type": "played",
    "n"}`` when it played line ``n`` to its end, ``"failed"`` when it could not,
    ``"interrupts"`` with ``on`` for whether speech stops the reading, ``"mic_off"`` when it
    closes its microphone or changes it for another, ``"listen"`` when they tapped to talk
    while it rests, ``"press"`` for a headset press, ``"kept_back"`` with the ``level`` and
    ``line`` (the limit) of the loudest sound it did not send while it rested, and ``"end"``.

    It gets ``started`` (``id`` to resume with), ``listening`` (sound is heard from now on),
    ``say`` (``n``, ``text``, ``wav`` in base64), ``stop`` (drop every line not played),
    ``hearing``, ``you``, ``sent``, ``cancelled``, ``status``, ``resting`` (it answers
    nothing before "Hey Jarvis" or a tap; the page may then send only what is louder than the
    room) and ``awake``, both with ``beep``, and last ``ended`` (``reason``) or ``fallback``
    (it was given up: ask for a new one; the family's page changes to voice mode)."""
    if not _same_origin_socket(websocket):
        await websocket.close(code=1008)
        return
    key = websocket.query_params.get("session", "")
    await websocket.accept()
    if not meta_chat.is_deck_chat(get_state(websocket), get_db(websocket), key):
        await _last_word(websocket, "fallback", "not the deck chat")
        return
    await serve_talk(websocket, key)


async def serve_talk(
    websocket: WebSocket, key: str, family_current: Callable[[], bool] | None = None
):
    speech = get_config(websocket).speech
    if not speech.socket:
        await _last_word(websocket, "fallback", "no speech service")
        return
    conversation = await _conversation(
        websocket, key, websocket.query_params.get("resume", ""), family_current
    )
    if conversation is None:
        await _last_word(websocket, "ended", "taken")
        return
    query = websocket.query_params
    if query.get("resume"):
        log_file = conversation.store.path.with_name("lost-lines.jsonl")
        _log_return(log_file, conversation, query.get("lost", ""), query.get("away", ""))
    outbox: asyncio.Queue[dict] = asyncio.Queue()
    emit = outbox.put_nowait
    conversation.attach(emit)
    writer = asyncio.create_task(_write(websocket, outbox))
    try:
        await _from_page(websocket, conversation, emit, writer)
    finally:
        if conversation.emit is emit:
            conversation.detach()
        writer.cancel()


async def _from_page(websocket: WebSocket, conversation: Conversation, emit, writer) -> None:
    while True:
        receive = asyncio.ensure_future(websocket.receive())
        await asyncio.wait({receive, writer}, return_when=asyncio.FIRST_COMPLETED)
        if not receive.done():  # the last word is out, or the page cannot be written to
            receive.cancel()
            with contextlib.suppress(Exception):
                await websocket.close()
            return
        try:
            message = receive.result()
        except (WebSocketDisconnect, RuntimeError):
            return
        if message["type"] == "websocket.disconnect":
            return
        if conversation.emit is not emit:
            continue  # another connection has the conversation, or it is over
        if message.get("bytes"):
            conversation.audio(message["bytes"])
            continue
        try:
            told = json.loads(message.get("text") or "")
            kind = told.get("type")
            if kind == "played":
                conversation.played(int(told["n"]))
            elif kind == "failed":
                await conversation.playback_failed()
            elif kind == "interrupts":
                conversation.interrupts = told.get("on") is True
            elif kind == "mic_off":
                conversation.microphone_off()
            elif kind == "listen":
                conversation.listen()
            elif kind == "press":
                conversation.press()
            elif kind == "kept_back":
                conversation.kept_back(float(told["level"]), float(told["line"]))
            elif kind == "end":
                await conversation.close("stopped")
        except (ValueError, KeyError, TypeError, AttributeError):
            log.info("voice conversation: a message from the page makes no sense")


async def _write(websocket: WebSocket, outbox: asyncio.Queue[dict]) -> None:
    """Everything to the page, in order, until its last word."""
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
