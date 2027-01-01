"""The speech service's way in for the deck (#3409): 🎤 dictation's routes, and what a talk
(``routes_voice``) asks of the speech service and the wake word detector.

Audio is passed on to the host's speech service (``scripts/speech_server.py``) over its Unix
socket, ``[speech] socket``, and never leaves the host. A 503 means the service is down or
restarting: 🎤 then keeps the phrase's audio for a Retry and falls back to the browser's
recognizer (#3722).

With ``[speech] keep_audio_days`` set, every transcribed phrase also keeps its audio, words and
the service's noise reading in ``keep_audio_dir`` for that many days, which
``scripts/speech_bench.py`` runs other speech-to-text models on (#3499, #3934)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import threading
import time
import uuid
import wave
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from .. import voice_lines
from .deps import get_config, require_access, resolve_current_leg
from .routes_actions import _require_same_origin

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require_access)])

# Thirty seconds of 16 kHz 16-bit mono is under 1 MB; the page cuts a phrase there.
MAX_AUDIO_BYTES = 4 * 1024 * 1024
# The first phrase after an idle spell starts the service and loads the model: on
# 2026-10-28, with the CPU busy, that took 63 s and a 60 s wait lost the phrase (#3722).
TIMEOUT = httpx.Timeout(180.0, connect=5.0)
LANGUAGES = ("en", "fi")
# A status read answers while a phrase loads the model; a cold start is ~1 s of it.
STATUS_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
# Phrases kept for comparing speech-to-text models (#3499, #3934), and where each came from.
KEPT_LOG = "kept.jsonl"
SOURCES = ("voice", "dictation")
ENGINES = ("whisper", "parakeet")
# What the old voice mode (#6445) left in ``wake_log_dir`` goes this long after its last write.
WOKE_S = 30 * 86400
# The longest microphone name a kept line carries (#4249).
MIC_CHARS = 80
# The wake words a talk may ask the detector for (``scripts/wake_server.py``).
WAKE_WORDS = ("jarvis", "alexa")
# How speech recognition writes each: a detector wake on a word in ``[speech] wake_confirm``
# counts only when the words heard in its clip match (#4372).
WAKE_SPOKEN = {
    "jarvis": voice_lines.HEY_JARVIS,
    "alexa": re.compile(r"\b(?:alexa|aleksa|alexia|alexis|alekza|elexa)\b", re.I),
}
# The longest a wake waits for Silero's "is there speech in it" (#5001): past this the
# detector's wake counts unchecked, so a stuck speech service delays a wake no longer.
WAKE_SPEECH_TIMEOUT_S = 1.0
# The name speech recognition is told to expect as it confirms a wake: Whisper wrote quiet
# real calls the detector scored 1.0 as "All right." or "Next up.". Not told where the detector
# itself was unsure: there it writes the name for other words that only sound like it.
WAKE_HINT = {"alexa": "Alexa"}
# Whisper's confidence below which a name it was told to expect may be its own guess (#7033).
WAKE_GUESSED = -0.9
# The detector loads a model for a new stream, or starts on its socket's first use.
DETECTOR_OPEN_TIMEOUT_S = 30.0
_kept_lock = threading.Lock()
# Chats whose Claude process a talk is asking the runtime to start (#4360), one ask at a time
# each, and the tasks asking.
_waking: set[str] = set()
_wakes: set[asyncio.Task] = set()


async def _forward(
    request: Request, path: str, *, socket: str | None = None, **kwargs
) -> httpx.Response:
    if socket is None:
        socket = get_config(request).speech.socket
    if not socket:
        raise HTTPException(status_code=503, detail="no speech service configured")
    transport = httpx.AsyncHTTPTransport(uds=str(Path(socket).expanduser()))
    try:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as client:
            reply = await client.post(f"http://speech{path}", **kwargs)
    except httpx.HTTPError as exc:
        log.warning("speech service unreachable: %s", exc)
        raise HTTPException(status_code=503, detail="speech service unreachable") from exc
    if reply.status_code != 200:
        log.warning("speech service %s answered %s: %s", path, reply.status_code, reply.text[:200])
        raise HTTPException(status_code=503, detail="speech service failed")
    return reply


async def _audio(request: Request) -> bytes:
    audio = await request.body()
    if not audio:
        raise HTTPException(status_code=400, detail="no audio")
    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="phrase too long")
    return audio


@router.get("/api/speech/status")
async def status(request: Request) -> JSONResponse:
    """``{"loaded"}``: false while the service is still loading its model (#3722)."""
    socket = get_config(request).speech.socket
    if not socket:
        raise HTTPException(status_code=503, detail="no speech service configured")
    transport = httpx.AsyncHTTPTransport(uds=str(Path(socket).expanduser()))
    try:
        async with httpx.AsyncClient(transport=transport, timeout=STATUS_TIMEOUT) as client:
            reply = await client.get("http://speech/status")
        loaded = bool(reply.json().get("loaded")) if reply.status_code == 200 else None
    except (httpx.HTTPError, ValueError) as exc:
        log.info("speech status unreadable: %r", exc)
        loaded = None
    if loaded is None:
        raise HTTPException(status_code=503, detail="speech service status unknown")
    return JSONResponse({"loaded": loaded})


@router.post("/api/speech/transcribe")
async def transcribe(request: Request) -> JSONResponse:
    """🎤's recorded phrase (16-bit WAV) as ``{"text", "language"}``. ``?language=`` is the
    language heard last, kept by a phrase too short to tell. The words go back first; the
    phrase is kept for the bench after the reply is sent (#4540).

    It is heard with only the owner's voice in it (#5126), except on a kiosk page
    (``?kiosk=1``), which the whole family talks to."""
    _require_same_origin(request)
    audio = await _audio(request)
    pinned = get_config(request).speech.language
    previous = request.query_params.get("language")
    ask = [f"only={pinned}"] if pinned in LANGUAGES else []
    if not ask and previous in LANGUAGES:
        ask = [f"language={previous}"]
    if request.query_params.get("kiosk") != "1":
        ask += ["owner=1", "mic=" + quote(_mic(request), safe="")]
    started = time.monotonic()
    path = "/transcribe" + ("?" + "&".join(ask) if ask else "")
    reply = await _forward(request, path, content=audio, headers={"Content-Type": "audio/wav"})
    heard, took = reply.json(), time.monotonic() - started
    language = pinned if pinned in LANGUAGES else heard.get("language")
    source = request.query_params.get("source", "")
    return JSONResponse(
        {
            "text": str(heard.get("text") or ""),
            "language": language if language in LANGUAGES else "en",
        },
        background=BackgroundTask(_keep_phrase, request, audio, heard, pinned, took, source),
    )


async def _keep_phrase(
    request: Request, audio: bytes, heard: dict, pinned: str, took_s: float, source: str
) -> None:
    """Keep the phrase for the bench when ``[speech] keep_audio_days`` asks; a write
    that fails is logged and never costs the phrase its words."""
    speech = get_config(request).speech
    await asyncio.to_thread(_expire_woke, Path(speech.wake_log_dir).expanduser())
    if speech.keep_audio_days <= 0:
        return
    snr = heard.get("snr_db")
    line = {
        "id": uuid.uuid4().hex[:12],
        "source": source if source in SOURCES else "",
        "engine": heard.get("engine") if heard.get("engine") in ENGINES else "",
        "text": str(heard.get("text") or ""),
        "language": heard.get("language"),
        "only": pinned if pinned in LANGUAGES else "",
        "snr_db": snr if isinstance(snr, (int, float)) and not isinstance(snr, bool) else None,
        "seconds": _seconds(audio),
        "ms": round(took_s * 1000),
        "mic": _mic(request),
    }
    # Whisper's words when Parakeet's won a short phrase (#5134), for the bench.
    if isinstance(heard.get("whisper"), str):
        line["whisper"] = heard["whisper"][:500]
    # The stretches the owner check silenced as someone else's (#5126), for tuning.
    if isinstance(heard.get("dropped_voice"), list):
        line["dropped_voice"] = heard["dropped_voice"][:20]
    try:
        await asyncio.to_thread(
            _write_kept,
            Path(speech.keep_audio_dir).expanduser(),
            line,
            audio,
            speech.keep_audio_days * 86400,
        )
    except OSError:
        log.exception("could not keep a phrase in %s", speech.keep_audio_dir)


def _expire_woke(folder: Path) -> None:
    """The old voice mode's sounds and its log of them, which nothing writes or reads now."""
    _expire_files([*folder.glob("*.wav"), folder / "wake-log.jsonl"], time.time() - WOKE_S)


def _expire_files(paths: list[Path], cutoff: float) -> None:
    for old in paths:
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except OSError:
            log.exception("could not remove %s", old)


def _write_kept(folder: Path, line: dict, audio: bytes, keep_s: float) -> None:
    """One kept phrase: its sound, its line, and the expiry of older ones, as one step. Phrases
    heard at once each run in their own thread, and an expiry rewriting the log must not lose
    a line another phrase appends meanwhile (#3934 review)."""
    with _kept_lock:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{line['id']}.wav").write_bytes(audio)
        cutoff = time.time() - keep_s
        _expire_files(list(folder.glob("*.wav")), cutoff)
        _expire_lines(folder / KEPT_LOG, cutoff)
        with (folder / KEPT_LOG).open("a", encoding="utf-8") as log_file:
            log_file.write(json.dumps({"at": round(time.time(), 3), **line}) + "\n")


def _seconds(audio: bytes) -> float:
    try:
        with wave.open(io.BytesIO(audio)) as w:
            return round(w.getnframes() / w.getframerate(), 2)
    except (wave.Error, EOFError, ZeroDivisionError):
        return 0.0


def _expire_lines(path: Path, cutoff: float) -> None:
    """``path`` without its lines from before ``cutoff``. Lines are written oldest
    first, so a first line still in time means nothing is rewritten."""
    try:
        with path.open(encoding="utf-8") as log_file:
            first = log_file.readline()
    except FileNotFoundError:
        return
    if not first or _line_at(first) >= cutoff:
        return
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    keep = "".join(text for text in lines if _line_at(text) >= cutoff)
    spare = path.with_name(path.name + ".tmp")
    spare.write_text(keep, encoding="utf-8")
    spare.replace(path)


def _line_at(text: str) -> float:
    """A log line's time; a line that cannot be read counts as expired."""
    try:
        at = json.loads(text).get("at")
    except (ValueError, AttributeError):
        return 0.0
    return at if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0


def _mic(request: Request | WebSocket) -> str:
    """Which microphone heard the phrase, as the page names it (``?mic=``, #4249):
    the track's label, and ``call`` when it was opened in call mode for a headset.
    Printable text only, cut short; ``""`` when the page did not say."""
    value = request.query_params.get("mic", "")
    return "".join(ch for ch in value if ch.isprintable())[:MIC_CHARS]


async def wake_check(
    request: Request | WebSocket, word: str, audio: bytes, threshold: float | None = None
) -> tuple[bool, bool]:
    """Whether the detector (#3476) finds ``word`` in ``audio``, and whether speech goes on
    after it. ``threshold`` is used only for a word that is confirmed, in place of the
    configured one; under the configured one speech recognition is not told what to expect.
    Told it and unsure of the name, it is asked once more untold, and that answer decides.

    A word in ``[speech] wake_confirm`` ("Alexa") also needs speech recognition to hear it in
    the clip (#4372): it woke on kitchen noise at 0.94, where Whisper heard no words at all.
    With no speech service nothing heard the name, so the wake does not count. One in
    ``wake_speech`` ("Hey Jarvis") needs Silero to hear speech in the clip (#5001)."""
    speech = get_config(request).speech
    confirmed = word in speech.wake_confirm
    clear = speech.wake_thresholds.get(word, speech.wake_threshold)
    if threshold is None or not confirmed:
        threshold = clear
    wav = {"content": audio, "headers": {"Content-Type": "audio/wav"}}
    path = f"/wake?threshold={threshold}" + ("" if word == WAKE_WORDS[0] else f"&word={word}")
    found = (await _forward(request, path, socket=speech.wake_socket, **wav)).json()
    woken = bool(found.get("woken"))
    if woken and confirmed:
        only = {"only": speech.language} if speech.language in LANGUAGES else {}
        hint = {"hint": WAKE_HINT[word]} if word in WAKE_HINT and found["score"] >= clear else {}

        async def hears(ask: dict) -> tuple[bool, float]:
            heard = (await _forward(request, "/transcribe", params=ask, **wav)).json()
            # Either recognizer's word for it: Whisper's "Aleksa." lost to "I'll exhaust.".
            said = f"{heard.get('text') or ''}\n{heard.get('whisper') or ''}"
            return bool(WAKE_SPOKEN[word].search(said)), heard.get("logprob") or 0.0

        try:
            woken, logprob = await hears(only | hint)
            if woken and hint and logprob < WAKE_GUESSED:
                woken, _ = await hears(only)
        except HTTPException:
            return False, False
    elif woken and word in speech.wake_speech:
        woken = await _speech_in(request, audio) is not False
    return woken, bool(found.get("speech_after"))


async def _speech_in(request: Request | WebSocket, audio: bytes) -> bool | None:
    """Whether Silero hears speech in a clip a word in ``[speech] wake_speech`` woke
    on (#5001): "Hey Jarvis" woke on sound with no words at 0.80, and a threshold
    cannot tell those from real calls, which scored down to 0.55. ``None`` when the
    speech service fails or takes over ``WAKE_SPEECH_TIMEOUT_S``: the wake then
    counts, so a stuck service does not lose real wakes. A late answer is cancelled
    with its call and changes nothing."""
    try:
        reply = await asyncio.wait_for(
            _forward(request, "/talk", content=audio, headers={"Content-Type": "audio/wav"}),
            WAKE_SPEECH_TIMEOUT_S,
        )
        body = reply.json()
        speech = body.get("speech") if isinstance(body, dict) else None
        if not isinstance(speech, bool):
            raise ValueError("no yes or no")
        return speech
    except (HTTPException, TimeoutError, ValueError):
        log.info("wake speech check gave no answer; the wake counts unchecked")
        return None


def _record(kind: bytes, body: bytes) -> bytes:
    return kind + len(body).to_bytes(4, "big") + body


def _same_origin_socket(websocket: WebSocket) -> bool:
    """As ``_require_same_origin`` for a WebSocket, whose scheme is ``ws``/``wss``:
    another site's page cannot open the microphone stream."""
    if websocket.headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = websocket.headers.get("origin")
    return not origin or urlsplit(origin).netloc == websocket.headers.get("host")


async def _warm_speech(socket: str) -> None:
    """Have the speech service load its speech-to-text model; it answers at once
    and loads behind the reply. Run as a task nothing waits on (#3766)."""
    transport = httpx.AsyncHTTPTransport(uds=str(Path(socket).expanduser()))
    try:
        async with httpx.AsyncClient(transport=transport, timeout=STATUS_TIMEOUT) as client:
            await client.post("http://speech/warm")
    except httpx.HTTPError as exc:
        log.info("speech service warm-up failed: %r", exc)


def _background(warming: set[asyncio.Task], coroutine) -> None:
    task = asyncio.create_task(coroutine)
    warming.add(task)
    task.add_done_callback(warming.discard)


def _wake_chat(request: Request, key: str) -> None:
    """Start the chat's own Claude process too, while the phrase is still being heard
    (#4360), so its send does not wait for a cold start. In the background: neither
    this reply nor a send waits on it, and a chat whose provider cannot is skipped."""
    try:
        account, session, provider = resolve_current_leg(request, key)
    except Exception as exc:  # noqa: BLE001 -- a warm never fails over its head start
        log.debug("a talk will not wake %s: %s", key, exc)
        return
    wake = getattr(provider, "wake_worker", None)
    if wake is None or session.key in _waking:
        return
    _waking.add(session.key)

    async def run() -> None:
        try:
            state = await wake(account, session.session_id)
            log.debug("a talk woke %s: %s", session.key, state or "not asked")
        except Exception as exc:  # noqa: BLE001 -- only a head start: the send spawns anyway
            log.info("a talk could not wake %s: %s", session.key, exc)
        finally:
            _waking.discard(session.key)

    _background(_wakes, run())
