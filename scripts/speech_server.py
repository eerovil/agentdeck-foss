"""Voice mode's speech service on the AgentDeck host (#3409).

Speech to text and text to speech with Piper on the CPU, over plain HTTP on a Unix
socket that only the deck talks to. Nothing leaves the host: the models are files on
disk. Speech to text is one of two engines, chosen by the deck config's
``[speech] engine`` (#3509; ``--engine`` overrides it):

- ``whisper``: faster-whisper on the graphics card, transcribing as one language,
  with the model ``[speech] whisper_model`` and beam ``whisper_beam`` (large-v3
  turbo with beam 1 and ``language = "fi"`` since #3517). A phrase it
  cannot transcribe there (the card missing, out of memory, a CUDA error) is
  transcribed with the Parakeet model below instead, so voice mode keeps hearing;
- ``parakeet``: an NVIDIA Parakeet TDT model through ``transformers``, on the
  graphics card beside Whisper when ``--device cuda`` and the CPU otherwise (#4885),
  from the folder ``[speech] parakeet_model`` (Orukeet, picked in #3509). It writes
  each word in the language spoken, so a Finnish phrase keeps its English tech
  words, and it reports the language the deck asked for or heard last.

It runs in its own virtualenv (``scripts/speech_setup.sh``), never in the deck's,
because the GPU libraries are large and pinned (CTranslate2 3.24 with CUDA 11).

It starts at login (or on the first request to ``agentdeck-speech.socket``) and
loads its speech-to-text model at once, behind the socket, and keeps it loaded:
by the owner's decision on #3766, a phrase after an hour's break must be heard at
once, so the model stays on the card (about 1.1 GB). ``/warm``, which the deck
posts as voice mode turns on, loads it again should a start have failed to.
A stop (SIGTERM, as the deploy's restart sends, #5323) accepts nothing more, lets the
requests being answered finish, then exits; new ones wait in the socket systemd holds
for the next process. ``/status`` also says how many requests are being answered and
how long since the last voice request, which the deploy waits on before a restart.
``--idle-exit`` (0, never, by default) still exits after that many idle seconds,
which frees every byte of graphics memory the model and the CUDA context held.
After the warm-up, and once it has been quiet a few seconds after a request, it
hands the memory its C heap holds freed back to the system (#4885): Whisper's load
alone leaves about 740 MB of it. On the CPU, Parakeet's weights are a 2.4 GB file
the kernel maps in and keeps while voice mode is in use; on the card they leave host
memory (#4885). ``/status``'s ``host_mib`` is the service's own memory.

Recognition and Piper each have their own lock (#3766): one model call at a time
per engine, and a phrase heard while the deck reads a reply aloud is not held
behind Piper. Whisper and Parakeet have one each too (#4668): Parakeet's first phrase
after a break can take long, and a phrase Whisper hears does not wait for it.

    POST /transcribe   body: 16-bit mono WAV   -> {"text", "language", "seconds", "segments",
                                                    "snr_db", "engine", "speech_s"}
                       snr_db: speech against the rest of the phrase in dB, or
                       null when either is too short to measure (#3934)
                       engine: the one that heard it, ``parakeet`` after a fallback
                       whisper: Whisper's words when Parakeet's won a short phrase
                       (#5134), kept beside the phrase for the bench
                       speech_s: seconds of speech Silero found in it (#3934)
                       segments: ``text`` in its parts, in order, each
                       ``{"text", "unsure"}``: whether Whisper doubted it (#3817);
                       Parakeet has no doubt scores and gives none
                       ?language=en|fi  the language heard last (a hint)
                       ?only=en|fi      the one language to transcribe as (#3417)
                       ?hint=Alexa      a word Whisper is told to expect
                       ?owner=1         drop speech that is not the owner's (#5126)
                       ?mic=NAME        the microphone that heard it, for ``owner``
                       dropped_voice: with ``owner``, the stretches dropped as
                       someone else's, each ``{"start", "end", "level_db",
                       "score"}`` (seconds; score null for a short one
                       judged by loudness, the joined score for short ones
                       judged together, #5129)
    POST /say          {"text", "language", "voice", "speed"} -> audio/wav
                       voice: a Piper voice name, ``[speech] voice_en|fi`` (#3455)
                       speed: how much faster than the voice's own pace (#3543)
    POST /listen       Upgrade: agentdeck-listen-stream -> 101, then two-way (#5767): records
                       of 16 kHz 16-bit audio in (``A``, a 4-byte big-endian length, the
                       audio), for each one line ``{"p": [...]}`` out, the chance of speech
                       in every 32 ms frame it filled
                       ?far=1  a speaker across the room: louder, and the memory
                       emptied after each quiet second
    POST /warm                                  -> 202, the model loading behind it
    GET  /status                                -> {"engine", "loaded", "gpu_mib", ...}

Run by hand with ``--socket PATH``; under systemd the socket arrives as fd 3.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import glob
import io
import json
import logging
import math
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

log = logging.getLogger("agentdeck-speech")

LANGUAGES = ("en", "fi")
# The deck sends ``[speech] voice_en|fi`` with each request; these are for one that
# names none. Keep them equal to that setting's defaults (#3455).
DEFAULT_VOICES = {"en": "en_US-ryan-high", "fi": "fi_FI-harri-medium"}
VOICE_NAME = re.compile(r"[A-Za-z0-9_-]+")
# The Finnish voice garbles a line of a word or two spoken alone, "Moro!" every time,
# and says the same words right with speech before them (#6412). So a sentence of at
# most SHORT_PHONEMES is made after this lead-in, which is then cut off.
LEAD_INS = {"fi": "Kerro vaan mikä juttu."}
SHORT_PHONEMES = 20
# How much of the pause before the sentence is kept, faded in.
LEAD_PAUSE_S = 0.03
SAMPLE_RATE = 16000
# Whisper's habit on noise and breath: closing lines of the videos it learned from.
# Nobody says these to the deck, so a segment that is one of them, give or take
# punctuation, is dropped.
PHANTOM_LINES = {
    "thanks for watching",
    "thank you for watching",
    "thanks for watching and ill see you in the next video",
    "see you in the next video",
    "please subscribe",
    "subtitles by the amaraorg community",
    "kiitos katsomisesta",
    "kiitos kun katsoit",
}
# Short words Whisper also makes up, but that a person may really say: dropped
# only when Whisper itself is unsure there was speech.
PHANTOM_WORDS = {"you", "thank you", "thanks", "mmhmm", "kiitos", "tekstitys"}
# Hums and hesitation sounds: Whisper writes noise as "MMM!" (#3439), and none of
# these is an answer on its own, so a segment of nothing else is always dropped.
# "Mm-hmm" stays a word above, however it is spaced: a person may mean yes by it.
HUM = re.compile(r"h?m+|hm+|u+[hm]+|a+h+|e+[hr]+m*|ö+h?|ä+h?")
YES_HUM = re.compile(r"m+h+m+")
UNSURE_NO_SPEECH = 0.2
# Whisper's own doubt in its words. Below it, misheard Finnish comes out as made-up
# words ("Igu su aseto sorriva.", -0.73), while clear phrases sit above -0.4; a
# segment below it is kept but named unsure, so the agent can ask (#3817). Every
# temperature fallback in two days of the owner's speech already scored below it.
UNSURE_LOGPROB = -0.6
# A phrase changes language only when Whisper is sure of it: that language holds
# this share of the English-plus-Finnish odds and this much of all odds. Otherwise
# it keeps the last language heard.
SURE_LANGUAGE = 0.7
SURE_LANGUAGE_FLOOR = 0.3
# A letter neither Finnish nor English writes, loan letters aside. Forced to Finnish,
# turbo still drifted into Icelandic ("Njóti, þetta var svona til að...", #3925), so
# such a phrase is heard again by Parakeet, which writes only the words spoken.
FOREIGN_LETTER = re.compile(r"[^\W\d_a-zA-ZåäöÅÄÖéÉšŠžŽüÜ]")
# A phrase with less speech than this is a fragment: with Finnish pinned, one Whisper
# writes in another language ("Ningún.") is noise, dropped rather than heard again,
# which once cost 32 s of Parakeet on a busy CPU (#3934).
SHORT_SPEECH_S = 1.0
# With Finnish pinned, a phrase with less speech than this gets Parakeet's words too
# (#5134). Of 1,410 such phrases the engines wrote different words for 801; of 40 of
# those the owner listened to, where Whisper was unsure (`UNSURE_LOGPROB`) or wrote
# more words that are not Finnish than Parakeet did, Parakeet was right 12 times and
# Whisper once ("Maha Guruya." for "Vähän kurjaa."). Elsewhere Whisper was right 7 to
# 3, so it keeps those. Parakeet adds 0.05 s on the card; on the CPU (over 1 s) it is
# asked only when Whisper is unsure.
SECOND_OPINION_S = 3.0
# A word counts as not Finnish below this Zipf frequency in Finnish (`wordfreq`: 3 is
# once per million words), or when English uses it more and Finnish under
# `COMMON_FINNISH`: Finnish web text holds English too, so "now" and "then" have
# Finnish odds. Words of the Whisper prompt count as Finnish, their endings too
# ("issuen").
FINNISH_WORD = 2.5
COMMON_FINNISH = 4.0
# With Finnish pinned, a fragment whose every kept segment Whisper heard only on a
# retry (its sure first try failed, so it sampled again at a higher temperature) is
# noise too. On the owner's 200 kept phrases (#4020) all 7 such were noise ("Let's
# go.", "Thank you, Mark Rouse.", "Oh, oh, oh."), and no real phrase was retried;
# a short real word Whisper heard on its first try ("Se" as "Set.") is kept.

# Unsure of a sound, Whisper tries up to six times, and each try may write 224 tokens:
# one 3.6 s clip took 17 s, with the phrases behind it waiting (#4669). So it may write
# this many tokens plus this many for each second of speech; every real phrase among
# 3,436 the owner said fits in 16 plus 8. Past the last limit (17 s of speech) nothing
# is capped: Whisper's own limit is near, and limit, prompt and hint share its 448.
WRITE_TOKENS = 20
WRITE_TOKENS_PER_S = 10
WRITE_TOKENS_MAX = 190
PROMPT_TOKENS_MAX = 223
# Silero VAD closes a stretch of speech after this much quiet, ending it where the
# quiet began plus `VAD_PAD_MS`. Each must be shorter than the page's own pause
# (0.4 s in a talk, `PAUSE` in voice/ear.py), or the quiet tail every
# phrase ends with is kept for Whisper to make words of.
VAD_SILENCE_MS = 400
VAD_PAD_MS = 200
# Silero's own odds reject noise and clicks (measured: none kept even with no
# minimum); this only drops slivers, so a clipped "ei" or "stop" still counts.
VAD_MIN_SPEECH_MS = 100
# The noise reading needs this much speech and this much of the rest (#3934).
SNR_MIN_S = 0.2
MAX_BODY = 30 * 1024 * 1024
ENGINES = ("whisper", "parakeet")
CONFIG = "~/.config/agentdeck/config.toml"
# Keep equal to ``[speech] whisper_model``, ``whisper_beam`` and ``whisper_prompt``'s
# defaults. The prompt, the words the owner says most, took the owner's mixed phrases
# from 11.8 % to 10.4 % wrong at the same speed, and stopped turbo turning English
# sentences into Finnish; the same words in a Finnish sentence scored 9.0 % but made
# "Tee pull request" up out of room noise (#3791).
WHISPER_MODEL = "large-v3-turbo"
WHISPER_BEAM = 1
WHISPER_PROMPT = (
    "AgentDeck, Haiku, Codex, Opus, pull request, deploy, staging, review, merge, issue, "
    "wake word, voice mode, Sentry, webhook, dashboard, commit, push, branch, master, runtime."
)
# Fastest first. The GTX 1660 Super has no fast float16: Whisper large-v3 turbo took
# 4.5 s a phrase in float16 and 0.6 s in int8_float32 (#3517); a card with no int8
# (the GTX 970) gets float32.
COMPUTE_TYPES = ("int8_float32", "float32")
# Keep equal to ``[speech] parakeet_model``'s default.
PARAKEET_MODEL = "~/.local/share/agentdeck/speech/models/orukeet"
# The CPU threads Parakeet runs on; measured at about 0.7 s a phrase on this host.
PARAKEET_THREADS = 4
# Parakeet hears only the phrases Whisper writes in another language, so it can sit
# unused for hours, and the pages of the CPU code it runs on leave the page cache on
# this busy host: its first phrase after a break took 12.4 s and the one after it
# 0.54 s (#4874), and Whisper's own phrase waited 21-46 s for it. While voice mode is
# in use, a run on a second of quiet every this many seconds keeps those pages warm.
KEEP_WARM_EVERY_S = 120
# Voice mode is in use for this long after its last request to the service; quiet
# longer, the keep-warm runs stop, so a host with voice mode off pays nothing (#4874).
KEEP_WARM_SPELL_S = 30 * 60
# The keep-warm loop's shortest sleep, so a run that keeps failing is not retried in a
# tight loop (#4874).
KEEP_WARM_RETRY_S = 10
# Memory a model's load or a phrase frees stays in the C heap, counted against the
# service, until it is handed back: loading Whisper on the card left 740 MB of its
# 1014 MB of host memory freed but held, and the service grew from 1.2 GB to 2.3 GB
# of it in four days (#4885). Once the service has been quiet this long after a
# request, it hands that memory back.
GIVE_BACK_AFTER_S = 5
# A stop (the deploy's restart, #5323) waits at most this long for the requests being
# answered to finish; new ones wait in the socket systemd holds for the next process.
DRAIN_S = 60
# The requests a voice spell makes, reading aloud included: the deploy restarts the
# service only once none has run for a while (``voice_quiet_s``, #5323).
VOICE_PATHS = ("/transcribe", "/talk", "/warm", "/say")
# The C library's heaps are limited to two by the unit's MALLOC_ARENA_MAX (#4885).


def piper_voice(path: str):
    """A Piper voice whose ONNX Runtime session keeps no memory pool (#4885).

    The pool holds on to the most a sentence ever needed, about 100-200 MiB more
    per voice once long replies were read, and gives none back: a replay of 300
    phrases and 80 long replies took the service to 2229 MiB of its own memory with
    it, 557 MiB without, and reading was no slower."""
    import onnxruntime
    from piper import PiperVoice

    voice = PiperVoice.load(path)
    options = onnxruntime.SessionOptions()
    options.enable_cpu_mem_arena = False
    lead = LEAD_INS.get(voice.config.espeak_voice)
    model = with_sound_lengths(Path(path).read_bytes()) if lead else None
    voice.session = onnxruntime.InferenceSession(
        model or path, sess_options=options, providers=["CPUExecutionProvider"]
    )
    if model:
        lead_in_short_sentences(voice, lead)
    return voice


def with_sound_lengths(model: bytes) -> bytes | None:
    """The voice's ONNX file with the length of each sound as a second output, or None
    when it has no such value.

    Piper's own way needs the ``onnx`` package. Protobuf joins a message that is written
    twice, so a second ``graph`` (field 7) holding one ``output`` (field 12) with only a
    ``name`` (field 1) adds it."""
    names = set(re.findall(rb"/Ceil_output_\d+", model))
    if len(names) != 1:
        return None
    added = names.pop()
    for tag in (b"\x0a", b"\x62", b"\x3a"):
        added = tag + bytes([len(added)]) + added
    return model + added


def lead_in_short_sentences(voice, lead: str) -> None:
    """Have ``voice`` make a short sentence after ``lead`` and cut ``lead`` off (#6412)."""
    make = voice.phoneme_ids_to_audio
    # Start, a pad, each sound with a pad after it, end.
    before = voice.phonemes_to_ids([*voice.phonemize(lead)[0], " "])[:-1]

    def made(ids, syn_config=None, include_alignments=False):
        if include_alignments or len(ids) > 3 + 2 * SHORT_PHONEMES:
            return make(ids, syn_config, include_alignments)
        audio, lengths = make(before + ids[2:], syn_config, include_alignments=True)
        rate = voice.config.sample_rate
        # The last sounds of the lead-in are its full stop and space: the pause.
        pause = int(sum(lengths[len(before) - 4 : len(before)]))
        kept = min(pause // 2, int(LEAD_PAUSE_S * rate))
        audio = audio[int(sum(lengths[: len(before)])) - kept :].copy()
        for at in range(kept):
            audio[at] *= at / kept
        return audio

    voice.phoneme_ids_to_audio = made


def preload_cuda_libraries() -> None:
    """Load the pip-installed CUDA 11 libraries by path.

    CTranslate2 opens them by soname, and the loader only searches
    ``LD_LIBRARY_PATH`` as it stood at process start; a library already loaded
    under that soname is used instead, so loading them first is enough.
    """
    site = Path(sys.prefix) / "lib"
    for pattern in ("libcudart.so.11*", "libcublasLt.so.11*", "libcublas.so.11*", "libcudnn*.so.8"):
        for path in sorted(glob.glob(str(site / "python3*/site-packages/nvidia/*/lib" / pattern))):
            try:
                ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
            except OSError as exc:  # pragma: no cover - only on a broken venv
                log.warning("could not load %s: %s", path, exc)


def host_mib() -> int | None:
    """This process's own host memory in MiB: what it allocated, not the model
    files the kernel maps in and may drop again (#4885)."""
    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def give_back_memory() -> None:
    """Hand the memory the C heap holds freed back to the system (#4885)."""
    try:
        trim = ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):  # not glibc
        return
    before, started = host_mib(), time.monotonic()
    trim(0)
    after = host_mib()
    if before is not None and after is not None and before - after >= 16:
        log.info(
            "gave back %d MiB of freed memory in %.2fs, %d MiB left",
            before - after,
            time.monotonic() - started,
            after,
        )


def gpu_mib() -> int | None:
    """This process's graphics memory in MiB, or None when it holds none."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        pid, _, used = line.partition(",")
        if pid.strip() == str(os.getpid()):
            return int(used.strip())
    return None


def read_wav(data: bytes):
    """16 kHz mono float32 samples from a 16-bit PCM WAV of any rate."""
    import numpy as np

    with wave.open(io.BytesIO(data)) as w:
        if w.getsampwidth() != 2:
            raise ValueError("expected 16-bit PCM")
        rate, channels = w.getframerate(), w.getnchannels()
        samples = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32)
    samples /= 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != SAMPLE_RATE and len(samples):
        count = int(len(samples) * SAMPLE_RATE / rate)
        samples = np.interp(
            np.linspace(0, len(samples) - 1, count), np.arange(len(samples)), samples
        ).astype(np.float32)
    return samples


def speech_only(samples):
    """``samples`` with the stretches Silero VAD hears no speech in cut out, or None.

    Whisper turns noise, breath and clicks into confident sentences; it never sees
    them. faster-whisper ships the model, which runs on the CPU in milliseconds.
    """
    import numpy as np

    chunks = speech_spans(samples)
    if not chunks:
        return None
    return np.concatenate([samples[chunk["start"] : chunk["end"]] for chunk in chunks])


LISTEN_UPGRADE = "agentdeck-listen-stream"
LISTEN_FRAME = 512  # samples: 32 ms, what Silero reads at a time
LISTEN_PAST = 64  # and the samples before them it wants to see again
LISTEN_RECORD = 64 * 1024  # a record's longest audio, 2 s
# A speaker across the room: four times louder, and Silero's memory
# emptied after each second without speech. After two minutes of a kitchen's room sound it
# heard none of ten calls from 4 m; with both, nine.
FAR_GAIN = 4
FAR_QUIET = 0.35
FAR_QUIET_FRAMES = 31


def listen_net():
    """The Silero session ``speech_spans`` uses, which faster-whisper loads once. A stream
    shares it: each keeps its own state, and one ``run`` never touches another's."""
    from faster_whisper.vad import get_vad_model

    return get_vad_model().session


class Listener:
    """The chance of speech in each 32 ms of one stream (#5767). ``far``: see ``FAR_GAIN``."""

    def __init__(self, far: bool = False) -> None:
        import numpy as np

        self.net = listen_net()
        self.far, self.quiet = far, 0
        self.h = self.c = np.zeros((1, 1, 128), np.float32)
        self.past = np.zeros(LISTEN_PAST, np.float32)
        self.rest = b""

    def feed(self, audio: bytes) -> list[float]:
        import numpy as np

        audio, size = self.rest + audio, LISTEN_FRAME * 2
        whole = len(audio) // size * size
        self.rest, chances = audio[whole:], []
        for at in range(0, whole, size):
            frame = np.frombuffer(audio[at : at + size], "<i2").astype(np.float32) / 32768
            if self.far:
                frame = np.clip(frame * FAR_GAIN, -1.0, 1.0)
            sound = np.concatenate([self.past, frame])
            self.past = frame[-LISTEN_PAST:]
            p, self.h, self.c = self.net.run(None, {"input": sound[None], "h": self.h, "c": self.c})
            chances.append(round(float(p.reshape(-1)[0]), 3))
            self.quiet = self.quiet + 1 if chances[-1] < FAR_QUIET else 0
            if self.far and self.quiet >= FAR_QUIET_FRAMES:
                self.h, self.c, self.quiet = np.zeros_like(self.h), np.zeros_like(self.c), 0
        return chances


def serve_listen(listener, rfile, wfile, touch=lambda: None) -> None:
    """Records from the deck until it closes the stream; one JSON line per record."""
    while True:
        head = rfile.read(5)
        if len(head) < 5:
            return
        length = int.from_bytes(head[1:], "big")
        if head[:1] != b"A" or length > LISTEN_RECORD:
            raise ValueError("expected an audio record")
        body = rfile.read(length)
        if len(body) < length:
            return
        touch()
        wfile.write(json.dumps({"p": listener.feed(body)}).encode() + b"\n")
        wfile.flush()


def speech_spans(samples) -> list[dict]:
    """The stretches of ``samples`` Silero VAD hears speech in, as ``{"start", "end"}``."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    options = VadOptions(
        min_speech_duration_ms=VAD_MIN_SPEECH_MS,
        min_silence_duration_ms=VAD_SILENCE_MS,
        speech_pad_ms=VAD_PAD_MS,
    )
    return get_speech_timestamps(samples, options)


def snr_db(samples, spans: list[dict]) -> float | None:
    """How much louder the speech is than the rest of the phrase, in decibels (#3934).

    The deck keeps it beside each phrase so the bench can score models in quiet and
    in noise apart. None when either side is under ``SNR_MIN_S``: too little to
    measure."""

    def power(part) -> float:
        return math.fsum(float(x) * float(x) for x in part)

    total = len(samples)
    spans = [(max(0, s["start"]), min(total, s["end"])) for s in spans]
    said = sum(max(0, end - start) for start, end in spans)
    least = int(SNR_MIN_S * SAMPLE_RATE)
    if said < least or total - said < least:
        return None
    speech = math.fsum(power(samples[start:end]) for start, end in spans)
    noise = max(power(samples) - speech, 0.0)
    ratio = max(speech / said, 1e-12) / max(noise / (total - said), 1e-12)
    return round(10 * math.log10(ratio), 1)


# The owner's voice (#5126): a stretch of speech that is someone else's (a child
# across the room, the television) is silenced before speech recognition hears it.
# WeSpeaker's ECAPA-TDNN512 (VoxCeleb, cc-by-4.0) turns a stretch into a voice
# vector; ``scripts/owner_voice_enroll.py`` writes the owner's from the kept phrases.
# On the owner's kept phrases, 3 of 714 of the owner's own headset stretches of
# 1.5 s or more scored under 0.2 against it, and 1 of 633 on the laptop's mic.
# With the Hamming-window features, the owner's headset stretches scored a median
# of 0.72 (1st percentile 0.26); the one other speaker on record scored 0.19.
# A microphone away from the mouth hears the room too: the MacBook's built-in one
# put the owner's own stretches as low as 0.13 in a quiet room (#5130), so the
# voiceprint also holds the owner's voice as each named microphone hears it, and a
# stretch counts as the owner's when it is close to either. Against the laptop's
# own, the owner's 665 stretches there scored 0.35 and up; a video's voice, 0.12.
OWNER_VOICE = "~/.local/share/agentdeck/speech/owner-voice.json"
VOICE_MODEL = "~/.local/share/agentdeck/speech/models/wespeaker-ecapa512/voxceleb_ECAPA512_LM.onnx"
VOICE_MODEL_REPO = "Wespeaker/wespeaker-ecapa-tdnn512-LM"
VOICE_MODEL_FILE = "voxceleb_ECAPA512_LM.onnx"
# Shorter stretches are judged by loudness instead: 13-17 % of the owner's own under
# 1.5 s scored under 0.2, as low as strangers.
VOICE_MIN_S = 1.5
VOICE_MIN_SCORE = 0.2
# The short stretches kept are then scored once, joined, when they hold this much
# speech (#5129): the television in short bits ("Thank you.", "Cheers!", "Oh, my
# God.") passed the stretch check above. A phrase with a long stretch of the owner's
# keeps its short ones: joining only them cut the owner's own "Hei Jarvis" from 8
# long phrases of a month, and judging them with the long one overturned its verdict.
# Measured with the whole phrase's speech joined: the owner's 40 clean test phrases
# scored 0.43 at the lowest; with the television mixed 10, 5 and 0 dB under them,
# 0, 0 and 2 of 40 fell under 0.2; 4 of 5 television-only clips scored under 0.2.
# On a month of kept phrases it silenced 28 more, by their words ~22 television,
# other people or made-up text and ~6 short phrases of the owner's: a cost taken,
# as under a second of speech is too little to judge.
WHOLE_MIN_S = 1.0
# A short stretch this much quieter than the owner's usual level on a close
# microphone is someone else's: the owner's headset speech sat at -16 to -12 dB
# (p10-p90 of 509 phrases), and headset phrases under -24 dB were nearly all noise.
QUIETER_DB = 12.0
# A microphone at the owner's mouth, as the page names it: a headset or AirPods,
# opened in call mode. Only on these is loudness a sign of who spoke.
CLOSE_MIC = re.compile(r"headset|airpods|· call", re.I)
# The browser's marks for a phrase not heard on the close microphone alone: the
# default microphone opened when the headset asked for would not, and a change of
# microphone during the phrase (``composer_speech.js``).
NOT_CLOSE_MIC = ("not the headset asked for", "→")


def close_mic(mic: str) -> bool:
    """Whether ``mic`` (a phrase's ``?mic=`` label) is at the owner's mouth: a
    headset or AirPods heard alone, never the default microphone standing in."""
    mic = mic or ""
    return bool(CLOSE_MIC.search(mic)) and not any(mark in mic for mark in NOT_CLOSE_MIC)
VOICE_THREADS = 2
# A voice model that failed to load is tried again this often.
VOICE_RETRY_S = 300


def level_db(part) -> float:
    """A stretch's mean power in dB under full scale."""
    if not len(part):
        return -120.0
    power = math.fsum(float(x) * float(x) for x in part) / len(part)
    return round(10 * math.log10(max(power, 1e-12)), 1)


def dot(a, b) -> float:
    return math.fsum(float(x) * float(y) for x, y in zip(a, b, strict=True))


class Voiceprint:
    """The owner's voice as one read-only snapshot: the vector, the owner's usual
    level per close microphone, the owner's voice as each named microphone hears it
    (#5130), and the file's modified time it was read at."""

    __slots__ = ("vector", "levels", "mtime", "mics")

    def __init__(self, vector, levels: dict, mtime: float, mics: dict | None = None) -> None:
        self.vector = vector
        self.levels = levels
        self.mtime = mtime
        self.mics = mics or {}


def unit_vector(values) -> tuple:
    """``values``, a JSON list of numbers, scaled to length one; ValueError for
    anything else (a string, a mapping, a number too large for a float, all zeros)."""
    if not isinstance(values, list) or not all(
        isinstance(x, (int, float)) and not isinstance(x, bool) for x in values
    ):
        raise ValueError("not a voice vector")
    try:
        vector = [float(x) for x in values]
        norm = math.sqrt(dot(vector, vector))
    except OverflowError:
        norm = math.inf
    if not norm or not math.isfinite(norm):
        raise ValueError("not a voice vector")
    return tuple(x / norm for x in vector)


def mapping(value) -> dict:
    """A voiceprint part that should be a JSON object, or nothing."""
    return value if isinstance(value, dict) else {}


def read_voiceprint(path: Path) -> Voiceprint:
    mtime = path.stat().st_mtime
    data = json.loads(path.read_text())
    vector = unit_vector(data["vector"])
    mics = {}
    for mic, values in mapping(data.get("mics")).items():
        try:
            own = unit_vector(values)
        except ValueError:
            own = ()
        if len(own) == len(vector):
            mics[str(mic)] = own
        else:
            log.warning("owner voiceprint: no usable voice for %r", mic)
    levels = {
        str(mic): float(db)
        for mic, db in mapping(data.get("levels")).items()
        if isinstance(db, (int, float)) and not isinstance(db, bool) and abs(db) < 1000
    }
    return Voiceprint(vector, levels, mtime, mics)


def others_spans(samples, spans: list[dict], mic: str, voice: Voiceprint, embed) -> list[dict]:
    """The stretches of ``spans`` that are not the owner's (#5126), each
    ``{"start", "end", "level_db", "score"}`` in samples. A stretch of
    ``VOICE_MIN_S`` or more is judged by ``embed``'s voice vector, against the
    owner's and the owner's as ``mic`` hears it (#5130), the closer of the two; a
    shorter one only on a close microphone whose usual level is known, by its
    loudness; anything else is kept. The short stretches kept, when they hold
    ``WHOLE_MIN_S`` of speech, are then judged once more joined (#5129): under
    ``VOICE_MIN_SCORE`` every one of them is dropped too, with the joined score. A
    phrase with a long stretch that passed as the owner's keeps its short ones."""
    usual = voice.levels.get(mic) if close_mic(mic) else None
    own = voice.mics.get(mic)

    def owners(part) -> float:
        vector = embed(part)
        score = dot(vector, voice.vector)
        if own is not None:
            score = max(score, dot(vector, own))
        return round(score, 3)

    dropped, kept, owner = [], [], False
    for span in spans:
        part = samples[span["start"] : span["end"]]
        level = level_db(part)
        score = None
        if len(part) >= VOICE_MIN_S * SAMPLE_RATE:
            score = owners(part)
            other = score < VOICE_MIN_SCORE
        else:
            other = usual is not None and level < usual - QUIETER_DB
        if other:
            dropped.append({**span, "level_db": level, "score": score})
        elif score is None:
            kept.append((span, level, part))
        else:
            owner = True
    said = sum(len(part) for _, _, part in kept)
    if kept and not owner and said >= WHOLE_MIN_S * SAMPLE_RATE:
        parts = [part for _, _, part in kept]
        if hasattr(samples, "dtype"):
            import numpy as np

            joined = np.concatenate(parts)
        else:
            joined = [x for part in parts for x in part]
        score = owners(joined)
        if score < VOICE_MIN_SCORE:
            dropped += [{**span, "level_db": level, "score": score} for span, level, _ in kept]
            dropped.sort(key=lambda span: span["start"])
    return dropped


def silenced(samples, dropped: list[dict]):
    """``samples`` with each dropped stretch made silent, the length unchanged, so
    any time measured in the phrase still holds."""
    quiet = samples.copy()
    for span in dropped:
        start, end = max(0, span["start"]), min(len(quiet), span["end"])
        quiet[start:end] = [0.0] * max(0, end - start)
    return quiet


def wav_bytes(samples) -> bytes:
    """16 kHz 16-bit mono WAV of float samples."""
    import numpy as np

    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return out.getvalue()


class OwnerVoice:
    """The voice model and the owner's voiceprint, shared by every request thread.

    The model is loaded once; its ONNX Runtime session may be run from several
    threads. The voiceprint is reread when its file's modified time changes, as a
    new snapshot swapped in by one assignment: a request takes the snapshot once and
    uses only it, so a reload never changes one already running. Both are made under
    ``lock``, which nothing else holds and which guards no recognition. No file, no
    model or a failed load leaves the check off (every stretch kept), logged once."""

    def __init__(self, path: str = OWNER_VOICE, model: str = VOICE_MODEL) -> None:
        self.path = Path(path).expanduser()
        self.model_path = Path(model).expanduser()
        self.lock = threading.Lock()
        self.session = None
        self.model_failed = ""
        self.retry_at = 0.0
        self.voice: Voiceprint | None = None
        self.missing_logged = False

    def snapshot(self) -> Voiceprint | None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            if not self.missing_logged:
                self.missing_logged = True
                log.info("no owner voiceprint at %s: every voice is heard", self.path)
            return None
        voice = self.voice
        if voice is not None and voice.mtime == mtime:
            return voice
        with self.lock:
            if self.voice is not None and self.voice.mtime == mtime:
                return self.voice
            try:
                self.voice = read_voiceprint(self.path)
                log.info(
                    "read the owner voiceprint (%d close mics, %d mics' own)",
                    len(self.voice.levels),
                    len(self.voice.mics),
                )
            except (OSError, ValueError, KeyError, TypeError):
                log.exception("unreadable owner voiceprint: the last one is kept")
            return self.voice

    def loaded(self):
        """The model's session, or None; a failed load is tried again after
        ``VOICE_RETRY_S``, so a model downloaded later turns the check on."""
        if self.session is not None or time.monotonic() < self.retry_at:
            return self.session
        with self.lock:
            if self.session is None and time.monotonic() >= self.retry_at:
                try:
                    import onnxruntime

                    options = onnxruntime.SessionOptions()
                    options.enable_cpu_mem_arena = False
                    options.intra_op_num_threads = VOICE_THREADS
                    self.session = onnxruntime.InferenceSession(
                        str(self.model_path),
                        sess_options=options,
                        providers=["CPUExecutionProvider"],
                    )
                except Exception as exc:  # noqa: BLE001 - the check is off, never the words
                    self.model_failed = str(exc) or type(exc).__name__
                    self.retry_at = time.monotonic() + VOICE_RETRY_S
                    log.warning("no voice model (%s): every voice is heard", self.model_failed)
            return self.session

    def embed(self, part):
        """The stretch's voice vector, of length one."""
        import kaldi_native_fbank as knf
        import numpy as np

        options = knf.FbankOptions()
        # WeSpeaker's own features: Hamming window, no dither (its compute_fbank).
        options.frame_opts.dither = 0
        options.frame_opts.window_type = "hamming"
        options.frame_opts.samp_freq = SAMPLE_RATE
        options.mel_opts.num_bins = 80
        fbank = knf.OnlineFbank(options)
        fbank.accept_waveform(SAMPLE_RATE, (part * 32768).tolist())
        fbank.input_finished()
        frames = np.stack([fbank.get_frame(i) for i in range(fbank.num_frames_ready)])
        frames -= frames.mean(axis=0)
        session = self.session
        name = session.get_inputs()[0].name
        vector = session.run(None, {name: frames[None].astype(np.float32)})[0][0]
        return vector / max(float(np.linalg.norm(vector)), 1e-12)

    def others(self, samples, spans: list[dict], mic: str) -> list[dict] | None:
        """The stretches that are someone else's, or None when the check is off."""
        voice = self.snapshot()
        if voice is None or self.loaded() is None:
            return None
        return others_spans(samples, spans, mic, voice, self.embed)


def choose_language(scores: dict, previous: str = "") -> tuple[str, float]:
    """English or Finnish for a phrase, and the winner's share of the two.

    Only the likelier of the two, so a short "okay" is never taken for Japanese. A
    phrase that is a close call, or that Whisper hears as some third language,
    keeps ``previous``.
    """
    language = max(LANGUAGES, key=lambda code: scores.get(code, 0.0))
    odds = scores.get(language, 0.0)
    share = odds / (sum(scores.get(code, 0.0) for code in LANGUAGES) or 1)
    sure = share >= SURE_LANGUAGE and odds >= SURE_LANGUAGE_FLOOR
    if previous in LANGUAGES and not sure:
        return previous, share
    return language, share


def _said(text: str) -> str:
    words = "".join(ch for ch in text.lower() if ch.isalnum() or ch == " ")
    return " ".join(words.split())


_FREQUENCY: dict = {}


def word_frequency():
    """``wordfreq``'s Zipf frequency as ``(word, language) -> float``, loaded once, or
    None without the package: the second opinion then trusts Whisper's doubt alone."""
    if "zipf" not in _FREQUENCY:
        try:
            from wordfreq import zipf_frequency
        except ImportError:
            log.warning("no wordfreq: short phrases are checked by Whisper's doubt only")
            zipf_frequency = None
        _FREQUENCY["zipf"] = zipf_frequency
    return _FREQUENCY["zipf"]


def prompt_terms(prompt: str) -> tuple[str, ...]:
    """The prompt's words and terms, lower case: "AgentDeck, pull request" is
    ``("agentdeck", "pull request")``."""
    return tuple(_said(term) for term in (prompt or "").split(",") if _said(term))


def not_finnish(text: str, frequency, terms: tuple[str, ...] = ()) -> int:
    """How many of ``text``'s words are not Finnish, by ``FINNISH_WORD`` and
    ``COMMON_FINNISH``. A word starting with one of ``terms`` is Finnish, a term said
    as two words ("pull requestin") as one."""
    said = _said(text.replace("-", " "))
    for term in terms:
        if " " in term:
            spaced = r"\b" + r"\s*".join(map(re.escape, term.split()))
            said = re.sub(spaced, term.replace(" ", ""), said)
    joined = tuple(term.replace(" ", "") for term in terms)
    count = 0
    for word in said.split():
        if word.startswith(joined):
            continue
        finnish = frequency(word, "fi")
        english_more = frequency(word, "en") > finnish and finnish < COMMON_FINNISH
        if finnish < FINNISH_WORD or english_more:
            count += 1
    return count


def is_phantom_text(text: str) -> bool:
    """Words no one says to the deck: a known closing line, or only hums. The one
    check both engines make; Parakeet has no doubt scores for the rest (#3509)."""
    said = _said(text)
    if said in PHANTOM_LINES:
        return True
    hums = said and all(HUM.fullmatch(word) for word in said.split())
    return bool(hums) and not YES_HUM.fullmatch(said.replace(" ", ""))


def write_limit(speech_s: float) -> int | None:
    """The tokens Whisper may write for this much speech, or None for no limit."""
    limit = int(WRITE_TOKENS + WRITE_TOKENS_PER_S * speech_s)
    return limit if limit <= WRITE_TOKENS_MAX else None


def max_new_tokens(whisper, limit: int | None, prompt: str, hint: str = "") -> int | None:
    """``limit`` as faster-whisper's ``max_new_tokens``: CTranslate2 writes at most half
    of the prompt and that number together, so a bare limit past the prompt's length
    would cut the words (measured: 43 asked with no prompt wrote 23)."""
    if limit is None:
        return None
    sizes = [
        len(whisper.hf_tokenizer.encode(" " + text.strip(), add_special_tokens=False).ids)
        for text in (prompt, hint)
        if text
    ]
    return max(limit, 2 * limit - min(sum(sizes), PROMPT_TOKENS_MAX))


def watch_output(whisper) -> None:
    """Keep the length of Whisper's newest output in ``whisper.wrote``. faster-whisper
    hands out only the segments an output is split into, without the cut tail, so they
    cannot tell that it reached its limit; it yields them before the next output."""
    generate = whisper.generate_with_fallback

    def watched(*args, **kwargs):
        result = generate(*args, **kwargs)
        whisper.wrote = len(result[0].sequences_ids[0])
        return result

    whisper.generate_with_fallback = watched


def is_phantom(segment) -> bool:
    """A segment Whisper made up: rated as no speech, a known closing line, only
    hums, or a short stock word it was unsure was spoken."""
    if segment.no_speech_prob > 0.6 and segment.avg_logprob < -0.5:
        return True
    if is_phantom_text(segment.text):
        return True
    unsure = segment.no_speech_prob > UNSURE_NO_SPEECH or segment.avg_logprob < UNSURE_LOGPROB
    return _said(segment.text) in PHANTOM_WORDS and unsure


def compute_type(device: str) -> str:
    """The fastest of ``COMPUTE_TYPES`` CTranslate2 can run on ``device``."""
    import ctranslate2

    supported = ctranslate2.get_supported_compute_types(device)
    return next((name for name in COMPUTE_TYPES if name in supported), "float32")


def configured_engine(path: str) -> dict:
    """``[speech] engine``, ``whisper_model``, ``whisper_beam``, ``whisper_prompt`` and
    ``parakeet_model`` from the deck config at ``path``,
    as defaults for the command line; nothing when the file or keys are missing."""
    import tomllib

    config = Path(path).expanduser()
    if not config.exists():
        return {}
    speech = tomllib.loads(config.read_text()).get("speech", {})
    found = {}
    if speech.get("engine") in ENGINES:
        found["engine"] = speech["engine"]
    if speech.get("parakeet_model"):
        found["parakeet_model"] = str(speech["parakeet_model"])
    if speech.get("whisper_model"):
        found["whisper_model"] = str(speech["whisper_model"])
    if type(speech.get("whisper_beam")) is int and speech["whisper_beam"] > 0:
        found["whisper_beam"] = speech["whisper_beam"]
    # An empty prompt turns it off, so only a missing key keeps the default.
    if isinstance(speech.get("whisper_prompt"), str):
        found["whisper_prompt"] = speech["whisper_prompt"]
    return found


class Speech:
    """The speech-to-text engine and the Piper voices, each loaded on first use."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.whisper = None
        self.parakeet = None
        # Where Parakeet runs once loaded: ``cuda`` or ``cpu`` (#4885).
        self.parakeet_device = ""
        # Why Whisper could not load, once it failed: Parakeet hears every phrase
        # until the service exits and the next start tries the card again.
        self.whisper_failed = ""
        self.voices: dict[str, object] = {}
        # Whisper holds the recognition lock, Parakeet its run lock, Piper the voice
        # lock: a phrase is never held behind a reply being read (#3766), nor is one
        # Whisper hears behind one Parakeet hears (#4668): that took 33 s with its
        # pages gone from memory.
        self.recognition_lock = threading.Lock()
        self.parakeet_run_lock = threading.Lock()
        self.voice_lock = threading.Lock()
        # One Parakeet load at a time: a phrase needing it while the warm-up loads it
        # waits for that load (#3925). The run lock is never taken
        # inside it.
        self.parakeet_lock = threading.Lock()
        self.warming: threading.Thread | None = None
        # When voice mode last asked anything of the service, or None until it first
        # does: starting the service at login is no voice mode spell (#4874).
        self.voice_at: float | None = None
        # When Parakeet last ran, a phrase or a keep-warm run; set under its run lock.
        # Never, at first: the monotonic clock counts from boot, so 0.0 would read as
        # a run just now on a host up under two minutes.
        self.parakeet_ran_at = float("-inf")
        # Set by voice mode turning on (`/warm`): a keep-warm run is due at once.
        self.keep_warm_now = threading.Event()
        # The owner's voice (#5126), checked before either engine hears a phrase.
        self.owner_voice = OwnerVoice(
            getattr(args, "owner_voice", OWNER_VOICE), getattr(args, "voice_model", VOICE_MODEL)
        )

    def voice_request(self, starting: bool = False) -> None:
        """A request from voice mode: it is in use. ``starting`` (``/warm``) also
        wakes the keep-warm loop, so a model left cold during a break warms before
        voice mode's first phrase needs it (#4874)."""
        self.voice_at = time.monotonic()
        if starting:
            self.keep_warm_now.set()

    def keep_warm_due(self, now: float) -> bool:
        return (
            self.voice_at is not None
            and now - self.voice_at < KEEP_WARM_SPELL_S
            and self.parakeet is not None
            and now - self.parakeet_ran_at >= KEEP_WARM_EVERY_S
        )

    def keep_warm_wait(self, now: float) -> float:
        """How long the keep-warm loop sleeps: until the next run falls due, so a
        phrase heard just before a tick moves the next run to 120 s after that
        phrase rather than skipping a whole tick to about 240 s. Outside a spell it
        ticks every ``KEEP_WARM_EVERY_S``; it never ticks faster than every
        ``KEEP_WARM_RETRY_S``, so a failing run is not retried in a tight loop."""
        if self.voice_at is None or now - self.voice_at >= KEEP_WARM_SPELL_S:
            return KEEP_WARM_EVERY_S
        due_in = KEEP_WARM_EVERY_S - (now - self.parakeet_ran_at)
        return max(KEEP_WARM_RETRY_S, min(KEEP_WARM_EVERY_S, due_in))

    def keep_warm(self) -> bool:
        """Run Parakeet on a second of quiet when a run is due (#4874), and say
        whether it ran. A phrase Parakeet is hearing warms it anyway, so a busy run
        lock skips this one rather than make that phrase wait behind it."""
        if not self.keep_warm_due(time.monotonic()):
            return False
        if not self.parakeet_run_lock.acquire(blocking=False):
            return False
        try:
            if not self.keep_warm_due(time.monotonic()):
                return False
            started = time.monotonic()
            # A second of quiet; Parakeet's own run joins it to its lead as an array.
            self.parakeet([0.0] * SAMPLE_RATE)
            self.parakeet_ran_at = time.monotonic()
            log.info("kept Parakeet warm in %.2fs", self.parakeet_ran_at - started)
            return True
        finally:
            self.parakeet_run_lock.release()

    def keep_warm_loop(self) -> None:
        """When the next run falls due, or at once when voice mode turns on: a
        keep-warm run if one is due. One failed run is logged and the next tick tries
        again; the loop itself never ends. A `/warm` landing between the wait and the
        clear is not lost: the run it asks for follows at once."""
        while True:
            self.keep_warm_now.wait(self.keep_warm_wait(time.monotonic()))
            self.keep_warm_now.clear()
            try:
                self.keep_warm()
            except Exception:  # noqa: BLE001 - a phrase that needs Parakeet reports it
                log.exception("keeping Parakeet warm failed")

    def transcribe(
        self,
        data: bytes,
        previous: str = "",
        only: str = "",
        hint: str = "",
        owner: bool = False,
        mic: str = "",
    ) -> dict:
        """The phrase's words.

        With ``owner`` (#5126), the stretches of speech that are someone else's are
        silenced first, here, before an engine is chosen: Whisper, Parakeet and both
        of Parakeet's fallbacks hear the same filtered audio. No recognition lock is
        held for it. A check that fails keeps every stretch, as before."""
        dropped = spans = None
        heard_data = data
        if owner:
            try:
                samples = read_wav(data)
                spans = speech_spans(samples)
                dropped = self.owner_voice.others(samples, spans, mic)
                if dropped:
                    heard_data = wav_bytes(silenced(samples, dropped))
                    log.info("silenced %d stretch(es) of another voice", len(dropped))
            except Exception:  # noqa: BLE001 - the check is off, never the words
                log.exception("owner voice check failed: every voice is heard")
                dropped, heard_data = None, data
        heard = self.recognize(heard_data, previous, only, hint)
        if dropped is not None:
            heard["dropped_voice"] = [
                {
                    "start": round(span["start"] / SAMPLE_RATE, 2),
                    "end": round(span["end"] / SAMPLE_RATE, 2),
                    "level_db": span["level_db"],
                    "score": span["score"],
                }
                for span in dropped
            ]
        try:
            samples = read_wav(data)
            # The tail check's spans serve the noise reading too: Silero runs once.
            heard["snr_db"] = snr_db(samples, speech_spans(samples) if spans is None else spans)
        except Exception:  # noqa: BLE001 - the reading is for the bench, never the words
            log.exception("noise reading failed")
            heard["snr_db"] = None
        return heard

    def recognize(self, data: bytes, previous: str = "", only: str = "", hint: str = "") -> dict:
        only = only if only in LANGUAGES else ""
        if self.args.engine == "parakeet" or self.whisper_failed:
            return self.transcribe_parakeet(data, previous, only)
        try:
            heard = self.transcribe_whisper(data, previous, only, hint)
        except Exception as exc:  # CUDA errors come as RuntimeError, or worse
            log.warning("Whisper failed (%s); Parakeet hears this phrase", exc)
            return self.transcribe_parakeet(data, previous, only)
        short = heard.get("speech_s", SHORT_SPEECH_S) < SHORT_SPEECH_S
        retried = heard.pop("retried", False)
        if retried and short and only == "fi":
            if not hint and (other := self.finnish_fragment(data, previous)):
                return other
            log.info("dropped %r: a fragment Whisper heard only on a retry", heard["text"])
            return {**heard, "text": "", "segments": []}
        if FOREIGN_LETTER.search(heard["text"]) and short and only == "fi":
            log.info("dropped %r: another language in a fragment", heard["text"])
            return {**heard, "text": "", "segments": []}
        if FOREIGN_LETTER.search(heard["text"]):
            log.warning("Whisper wrote another language; Parakeet hears this phrase")
            return self.transcribe_parakeet(data, previous, only or heard["language"])
        # A wake check with a hint keeps Whisper's words: only Whisper was told the word to expect.
        # One without (the detector was unsure, or Whisper was with one, #7033) gets a second
        # opinion like any short phrase.
        short = heard.get("speech_s", 0.0) < SECOND_OPINION_S
        if only == "fi" and heard["text"] and short and not hint:
            return self.second_opinion(heard, data, previous)
        return heard

    def finnish_fragment(self, data: bytes, previous: str) -> dict | None:
        """Parakeet's words for a fragment about to be dropped as noise, when every one is
        more Finnish than English: Whisper wrote the owner's "Kyllä." as "Kiula." and the
        answer was lost (#6103). Of 60 dropped fragments with speech in them it brings back
        6, all likely words; "See." or "Then." is what it writes of a noise."""
        frequency = word_frequency()
        if frequency is None:
            return None
        try:
            other = self.transcribe_parakeet(data, previous, "fi")
        except Exception as exc:  # noqa: BLE001 - the fragment is dropped, as before
            log.warning("Parakeet failed on a fragment (%s)", exc)
            return None
        words = _said(other["text"]).split()
        finnish = [w for w in words if frequency(w, "fi") > frequency(w, "en")]
        return other if words and finnish == words else None

    def second_opinion(self, heard: dict, data: bytes, previous: str) -> dict:
        """A short pinned-Finnish phrase heard by Parakeet too (#5134): its words win
        when Whisper was unsure, or wrote more words that are not Finnish."""
        unsure = any(part.get("unsure") for part in heard.get("segments", []))
        frequency = word_frequency()
        if not unsure and (frequency is None or self.parakeet_device == "cpu"):
            return heard
        try:
            other = self.transcribe_parakeet(data, previous, "fi")
        except Exception as exc:  # noqa: BLE001 - Whisper's words still stand
            log.warning("Parakeet failed on a second opinion (%s)", exc)
            return heard
        if not unsure:
            terms = prompt_terms(self.args.prompt)
            mine = not_finnish(heard["text"], frequency, terms)
            if mine <= not_finnish(other["text"], frequency, terms):
                return heard
        log.info(
            "Parakeet's %r over Whisper's %r (%s)",
            other["text"],
            heard["text"],
            "unsure" if unsure else "not Finnish",
        )
        # Parakeet writing nothing wins too: of 21 such among the owner's short phrases,
        # Whisper wrote English filler or noise for 19 ("Thank you." 7 times, "Peace.").
        return {**other, "whisper": heard["text"]}

    def warm(self) -> None:
        """Load the speech-to-text model behind the request, so the first phrase
        after voice mode turns on does not wait for it (#3766). The page asks on
        every phrase too, so a loaded model starts nothing."""
        if self.loaded() or (self.warming is not None and self.warming.is_alive()):
            return
        self.warming = threading.Thread(target=self.load_recognizer, daemon=True)
        self.warming.start()

    def load_recognizer(self) -> None:
        """The engine ``transcribe`` would use, loaded; Parakeet when Whisper fails."""
        try:
            with self.recognition_lock:
                if self.args.engine == "whisper" and not self.whisper_failed:
                    if self.whisper is None:
                        try:
                            self.load_whisper()
                        except Exception as exc:  # the card missing, out of memory
                            log.warning("Whisper failed to load (%s); Parakeet hears", exc)
            # The engine itself, or Whisper's spare for a phrase it writes in another
            # language (#3925), loaded outside the recognition lock: its first load
            # took a minute here.
            self.loaded_parakeet()
            # Its word lists load on first use: a second opinion should not wait.
            frequency = word_frequency()
            if frequency is not None:
                frequency("hei", "fi")
                frequency("hei", "en")
        except Exception:  # noqa: BLE001 - the phrase that needs it reports it
            log.exception("speech model warm-up failed")
        finally:
            # Whisper's load copies the model to the card and frees the host copy.
            give_back_memory()

    def load_whisper(self) -> None:
        started = time.monotonic()
        # Any failure here, the import and the card's probe included, sends every
        # phrase to Parakeet, so a warm-up loads Parakeet next (#3766).
        try:
            from faster_whisper import WhisperModel

            kind = compute_type(self.args.device)
            whisper = WhisperModel(self.args.model, device=self.args.device, compute_type=kind)
            watch_output(whisper)
            self.whisper = whisper
        except Exception as exc:
            self.whisper_failed = str(exc) or type(exc).__name__
            raise
        log.info(
            "loaded %s on %s as %s in %.1fs, %s MiB of graphics memory",
            self.args.model,
            self.args.device,
            kind,
            time.monotonic() - started,
            gpu_mib(),
        )

    def transcribe_whisper(
        self, data: bytes, previous: str = "", only: str = "", hint: str = ""
    ) -> dict:
        samples = read_wav(data)
        with self.recognition_lock:
            if self.whisper is None:
                self.load_whisper()
            started = time.monotonic()
            speech = speech_only(samples)
            if speech is None:
                log.info("no speech in %.1fs of audio", len(samples) / SAMPLE_RATE)
                return {
                    "text": "",
                    "language": only or previous or "en",
                    "seconds": 0.0,
                    "speech_s": 0.0,
                    "engine": "whisper",
                }
            if only:
                # The deck listens for one language only (#3417): no guess to get wrong.
                language, share = only, 1.0
            else:
                _, _, probabilities = self.whisper.detect_language(speech)
                language, share = choose_language(dict(probabilities), previous)
            limit = write_limit(len(speech) / SAMPLE_RATE)
            segments, _ = self.whisper.transcribe(
                speech,
                language=language,
                beam_size=self.args.beam,
                condition_on_previous_text=False,
                initial_prompt=self.args.prompt or None,
                hotwords=hint or None,
                max_new_tokens=max_new_tokens(self.whisper, limit, self.args.prompt, hint),
            )
            kept = []
            parts = []
            retries = []
            logprobs = []
            for segment in segments:
                # The words and Whisper's doubt, so a phantom that got through
                # can be told apart from speech afterwards (#3439).
                phantom = is_phantom(segment)
                log.info(
                    "%s %r (no speech %.2f, logprob %.2f, temperature %.1f)",
                    "dropped" if phantom else "kept",
                    segment.text.strip(),
                    segment.no_speech_prob,
                    segment.avg_logprob,
                    segment.temperature or 0.0,
                )
                if not phantom:
                    kept.append(segment.text.strip())
                    logprobs.append(segment.avg_logprob)
                    # Cut at the limit, it is a loop or noise, whatever Whisper's doubt.
                    capped = limit is not None and self.whisper.wrote >= limit
                    if capped:
                        log.info("cut %r at %d tokens", segment.text.strip(), limit)
                    retries.append(bool(segment.temperature) or capped)
                    unsure = segment.avg_logprob < UNSURE_LOGPROB or capped
                    parts.append({"text": segment.text.strip(), "unsure": unsure})
            text = " ".join(kept).strip()
        log.info(
            "heard %s (%.0f%% of en+fi) in %.2fs",
            language,
            share * 100,
            time.monotonic() - started,
        )
        return {
            "text": text,
            "language": language,
            "seconds": round(time.monotonic() - started, 2),
            "speech_s": round(len(speech) / SAMPLE_RATE, 2),
            "segments": parts,
            "logprob": min(logprobs, default=None),
            "engine": "whisper",
            # Every kept segment heard only on a retry: ``recognize`` reads and removes it.
            "retried": bool(retries) and all(retries),
        }

    def transcribe_parakeet(self, data: bytes, previous: str = "", only: str = "") -> dict:
        """Parakeet's words for a phrase. It needs no language, so the reply's is the
        one the deck pinned, else the one heard last."""
        language = only or (previous if previous in LANGUAGES else "en")
        samples = read_wav(data)
        with self.parakeet_run_lock:
            parakeet = self.loaded_parakeet()
            started = time.monotonic()
            speech = speech_only(samples)
            if speech is None:
                log.info("no speech in %.1fs of audio", len(samples) / SAMPLE_RATE)
                return {
                    "text": "",
                    "language": language,
                    "seconds": 0.0,
                    "speech_s": 0.0,
                    "engine": "parakeet",
                }
            text = parakeet(speech)
            self.parakeet_ran_at = time.monotonic()
            phantom = is_phantom_text(text)
            log.info("%s %r", "dropped" if phantom else "kept", text)
        seconds = round(time.monotonic() - started, 2)
        log.info("heard %.1fs of speech in %.2fs", len(speech) / SAMPLE_RATE, seconds)
        return {
            "text": "" if phantom else text,
            "language": language,
            "seconds": seconds,
            "speech_s": round(len(speech) / SAMPLE_RATE, 2),
            "engine": "parakeet",
        }

    def loaded_parakeet(self):
        """Parakeet, loaded once however many ask for it at the same time."""
        with self.parakeet_lock:
            if self.parakeet is None:
                self.parakeet = self.load_parakeet()
            return self.parakeet

    def load_parakeet(self):
        """Samples to text with the Parakeet model in ``--parakeet-model``: on the card
        with ``--device cuda``, else, or when the card cannot load or run it, the CPU."""
        import numpy as np
        import torch
        from transformers import AutoProcessor, ParakeetForTDT

        folder = Path(self.args.parakeet_model).expanduser()
        torch.set_num_threads(PARAKEET_THREADS)
        processor = AutoProcessor.from_pretrained(folder)
        lead = np.zeros(SAMPLE_RATE // 4, np.float32)
        held = {}

        def load(device: str) -> None:
            started = time.monotonic()
            held["model"] = None
            model = ParakeetForTDT.from_pretrained(folder).eval()
            # On the card the weights leave host memory: on the CPU they are a 2.4 GB
            # file kept in RAM while voice mode is in use (#4885). Full precision there
            # heard 80 of 80 kept phrases as the CPU did, in 0.06 s instead of 1.1 s;
            # half precision changed one.
            held["model"], held["device"] = model.to(device), device
            self.parakeet_device = device
            log.info("loaded %s on %s in %.1fs", folder.name, device, time.monotonic() - started)

        def free_card() -> None:
            # Outside the except block, so its traceback no longer holds the model; a
            # card in a lasting CUDA error may refuse even this, and the CPU still loads.
            held["model"] = None
            try:
                torch.cuda.empty_cache()
            except Exception as exc:  # noqa: BLE001
                log.warning("could not free the card's cache (%s)", exc)

        # The bench builds its own arguments without a device (scripts/speech_bench.py).
        if getattr(self.args, "device", "cpu") == "cuda" and torch.cuda.is_available():
            try:
                load("cuda")
            except Exception as exc:  # noqa: BLE001 - the CPU still hears
                log.warning("Parakeet could not load on the card (%s); the CPU hears", exc)
        if held.get("model") is None:
            free_card()
            load("cpu")

        def hear(speech) -> str:
            # The quarter second of leading quiet the model was compared with (#3499).
            clip = np.concatenate([lead, np.asarray(speech, np.float32)])
            inputs = processor([clip], sampling_rate=SAMPLE_RATE, return_tensors="pt")
            with torch.inference_mode():
                found = held["model"].generate(**inputs.to(held["device"]))
            return processor.batch_decode(found.sequences, skip_special_tokens=True)[0].strip()

        def run(speech) -> str:
            if held["device"] == "cpu":
                return hear(speech)
            try:
                return hear(speech)
            except Exception as exc:  # noqa: BLE001 - Parakeet is the fallback; keep hearing
                # A card out of memory or in a CUDA error fails Whisper too, and Parakeet
                # is what hears then: move to the CPU for good and hear this phrase there.
                log.warning("Parakeet failed on the card (%s); the CPU hears from now on", exc)
            free_card()
            load("cpu")
            return hear(speech)

        return run

    def say(self, text: str, language: str, name: str = "", speed: float = 1.0) -> bytes:
        language = language if language in LANGUAGES else "en"
        if not VOICE_NAME.fullmatch(name):
            name = DEFAULT_VOICES[language]
        speed = min(max(speed, 0.5), 3.0)
        with self.voice_lock:
            voice = self.voices.get(name)
            if voice is None:
                path = Path(self.args.voices).expanduser() / f"{name}.onnx"
                voice = self.voices[name] = piper_voice(str(path))
            from piper import SynthesisConfig

            # A shorter phoneme length is a faster voice; scale the voice's own.
            pace = SynthesisConfig(length_scale=voice.config.length_scale / speed)
            buffer = io.BytesIO()
            with wave.open(buffer, "wb") as out:
                voice.synthesize_wav(text, out, syn_config=pace)
        return buffer.getvalue()

    def hears_with_parakeet(self) -> bool:
        return self.args.engine == "parakeet" or bool(self.whisper_failed)

    def loaded(self) -> bool:
        return (self.parakeet if self.hears_with_parakeet() else self.whisper) is not None

    def status(self) -> dict:
        parakeet = self.hears_with_parakeet()
        return {
            "engine": self.args.engine,
            "whisper_failed": self.whisper_failed,
            "model": self.args.parakeet_model if parakeet else self.args.model,
            # Before Parakeet loads, the device it is meant for.
            "device": (self.parakeet_device or getattr(self.args, "device", "cpu"))
            if parakeet
            else self.args.device,
            "parakeet_device": self.parakeet_device,
            "loaded": self.loaded(),
            "voices_loaded": sorted(self.voices),
            "gpu_mib": gpu_mib(),
            "host_mib": host_mib(),
            "idle_exit_seconds": self.args.idle_exit,
        }


# A word Whisper may be told to expect.
HINT = re.compile(r"[A-Za-z]{1,20}")
# The longest microphone name the deck sends (``MIC_CHARS`` in routes_speech.py).
MIC_CHARS = 80


class Handler(BaseHTTPRequestHandler):
    server: SpeechServer

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        log.debug(format, *args)

    def address_string(self) -> str:
        return "unix"

    def _reply(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._reply(status, json.dumps(payload).encode(), "application/json")

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("body too large")
        return self.rfile.read(length)

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        self.server.touch()
        if self.path == "/status":
            self._json(200, {**self.server.speech.status(), **self.server.activity()})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        self.server.touch()
        path, _, query = self.path.partition("?")
        try:
            body = self._body()
            if path in ("/transcribe", "/talk", "/warm"):
                # Voice mode, dictation and the mic check post these; each can fall
                # back to Parakeet, so each opens a keep-warm spell. `/status` is
                # read by anything and opens none (#4874).
                self.server.speech.voice_request(starting=path == "/warm")
            if path == "/transcribe":
                params = parse_qs(query)
                previous = params.get("language", [""])[0]
                only = params.get("only", [""])[0]
                hint = params.get("hint", [""])[0]
                hint = hint if HINT.fullmatch(hint) else ""
                heard = self.server.speech.transcribe(
                    body,
                    previous,
                    only,
                    hint=hint,
                    owner=params.get("owner", [""])[0] == "1",
                    mic=params.get("mic", [""])[0][:MIC_CHARS],
                )
                self._json(200, heard)
            elif path == "/talk":
                self._json(200, {"speech": bool(speech_spans(read_wav(body)))})
            elif path == "/warm":
                self.server.speech.warm()
                self._json(202, {"warming": True})
            elif path == "/say":
                request = json.loads(body or b"{}")
                text = str(request.get("text") or "").strip()
                if not text:
                    self._json(400, {"error": "no text"})
                    return
                wav = self.server.speech.say(
                    text,
                    str(request.get("language") or "en"),
                    str(request.get("voice") or ""),
                    float(request.get("speed") or 1.0),
                )
                self._reply(200, wav, "audio/wav")
            elif path == "/listen":
                self._listen(far=parse_qs(query).get("far", [""])[0] == "1")
            else:
                self._json(404, {"error": "not found"})
        except (ValueError, wave.Error, EOFError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - one bad request must not end the service
            log.exception("speech request failed")
            self._json(500, {"error": str(exc)})
        finally:
            if path in VOICE_PATHS:
                self.server.voice_done()
            self.server.touch()

    def _listen(self, far: bool = False) -> None:
        """A live microphone (#5767), open for as long as its conversation. It is no
        request being answered: a deploy's restart and the memory give-back do not wait
        for it, and the deck opens it again."""
        if self.headers.get("Upgrade", "").lower() != LISTEN_UPGRADE:
            raise ValueError(f"expected Upgrade: {LISTEN_UPGRADE}")
        listener = Listener(far)
        self.close_connection = True
        with self.server.not_in_flight():
            try:
                self.send_response(101)
                self.send_header("Upgrade", LISTEN_UPGRADE)
                self.send_header("Connection", "Upgrade")
                self.end_headers()
                self.wfile.flush()
                serve_listen(listener, self.rfile, self.wfile, self.server.touch)
            except Exception as exc:  # noqa: BLE001 - after the 101 there is no reply to give
                log.info("listen stream ended: %s", exc)


class SpeechServer(socketserver.ThreadingMixIn, HTTPServer):
    address_family = socket.AF_UNIX
    daemon_threads = True

    def __init__(self, sock: socket.socket, speech: Speech) -> None:
        super().__init__("", Handler, bind_and_activate=False)
        self.socket = sock
        self.speech = speech
        self.last_used = time.monotonic()
        # The last use whose freed memory was handed back (#4885), and the requests
        # still being answered: none is trimmed under, however long it runs.
        self.given_back = self.last_used
        self.in_flight = 0
        self.in_flight_lock = threading.Lock()
        # When the last voice request ended, or None since start (#5323).
        self.voice_done_at: float | None = None

    def process_request(self, request, client_address) -> None:
        # Counted here, on the loop's own thread, before the request's thread starts:
        # the give-back right after never misses a phrase that just arrived.
        with self.in_flight_lock:
            self.in_flight += 1
        self.touch()
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.in_flight_lock:
                self.in_flight -= 1
            self.touch()

    @contextlib.contextmanager
    def not_in_flight(self):
        """The request around this is not counted as being answered (#5767)."""
        with self.in_flight_lock:
            self.in_flight -= 1
        try:
            yield
        finally:
            with self.in_flight_lock:
                self.in_flight += 1

    def give_back_when_quiet(self, now: float) -> bool:
        """Hand back what the requests and keep-warm runs since the last time freed,
        once nothing has run for a while and no request is being answered, so no
        phrase waits for it; say whether it did."""
        used = max(self.last_used, self.speech.parakeet_ran_at)
        if self.in_flight or self.given_back == used or now - used < GIVE_BACK_AFTER_S:
            return False
        self.given_back = used
        give_back_memory()
        return True

    def activity(self) -> dict:
        """What the deploy reads before a restart (#5323): the requests being
        answered besides the one asking, and how long since a voice request ended."""
        # One reading of both, under the lock their writers take: a voice request that
        # ends in between can never show as gone and long done at once.
        with self.in_flight_lock:
            done, in_flight = self.voice_done_at, self.in_flight
        return {
            "in_flight": max(0, in_flight - 1),
            "voice_quiet_s": None if done is None else int(time.monotonic() - done),
        }

    def voice_done(self) -> None:
        """A voice request ended; set before its in-flight count drops (#5323)."""
        with self.in_flight_lock:
            self.voice_done_at = time.monotonic()

    def drain(self, limit_s: float = DRAIN_S) -> bool:
        """Wait for the requests being answered to finish, up to ``limit_s``; say
        whether they all did. Called once the loop stopped accepting (#5323)."""
        deadline = time.monotonic() + limit_s
        while self.in_flight and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self.in_flight

    def server_bind(self) -> None:  # the socket arrives bound
        pass

    def touch(self) -> None:
        self.last_used = time.monotonic()


def listening_socket(path: str) -> socket.socket:
    """systemd's socket (fd 3) when activated, else a fresh one at ``path``."""
    if os.environ.get("LISTEN_PID") == str(os.getpid()) and os.environ.get("LISTEN_FDS") == "1":
        return socket.socket(fileno=3)
    if not path:
        raise SystemExit("no socket: run under agentdeck-speech.socket or pass --socket")
    Path(path).unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    os.chmod(path, 0o600)
    sock.listen(8)
    return sock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--socket", default="")
    parser.add_argument("--config", default=os.environ.get("AGENTDECK_CONFIG", CONFIG))
    parser.add_argument("--engine", choices=ENGINES, default=None, help="default [speech] engine")
    parser.add_argument("--parakeet-model", default=None, help="default [speech] parakeet_model")
    parser.add_argument("--model", default=None, help="default [speech] whisper_model")
    parser.add_argument("--device", default="cuda", help="Whisper's and Parakeet's device")
    parser.add_argument(
        "--voices", default="~/.local/share/agentdeck/speech/voices", help="Piper voice files"
    )
    parser.add_argument("--idle-exit", type=int, default=0, help="seconds; 0 never exits")
    parser.add_argument("--owner-voice", default=OWNER_VOICE, help="the owner's voiceprint")
    parser.add_argument("--voice-model", default=VOICE_MODEL, help="the voice vector model")
    args = parser.parse_args(argv)
    # The unit names only the device; the engine and models come from the deck
    # config, Parakeet unless it names Whisper (#3509, #3517).
    configured = configured_engine(args.config)
    args.engine = args.engine or configured.get("engine", "parakeet")
    args.parakeet_model = args.parakeet_model or configured.get("parakeet_model", PARAKEET_MODEL)
    args.model = args.model or configured.get("whisper_model", WHISPER_MODEL)
    args.beam = configured.get("whisper_beam", WHISPER_BEAM)
    args.prompt = configured.get("whisper_prompt", WHISPER_PROMPT)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # The setup script downloaded the model; never ask the Hub about it again.
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    # Keep no freed GPU memory cached (#3424). When the card runs out of memory,
    # the cub allocator CTranslate2 3.24 ships frees its cache in a loop that steps
    # past an entry it just erased, and the service segfaulted mid-transcription
    # whenever another program held the card's memory. With nothing cached that loop
    # never runs, and running out of memory is an error the request reports. It
    # costs about 0.25 s a phrase with Whisper small on the GTX 970.
    os.environ.setdefault("CT2_CUDA_CACHING_ALLOCATOR_CONFIG", "4,3,12,0")
    if args.engine == "whisper" and args.device == "cuda":
        preload_cuda_libraries()
    server = SpeechServer(listening_socket(args.socket), Speech(args))
    server.timeout = 5
    if args.engine == "parakeet":
        log.info("speech service ready (Parakeet %s on %s)", args.parakeet_model, args.device)
    else:
        log.info("speech service ready (Whisper %s on %s)", args.model, args.device)
    # Loaded now, not on the first phrase, so that phrase never waits for it (#3766).
    server.speech.warm()
    threading.Thread(target=server.speech.keep_warm_loop, daemon=True).start()
    # A stop drains (#5323): accept nothing more, finish what is being answered, then
    # exit. What arrives meanwhile waits in systemd's socket for the next process.
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    while not stopping.is_set():
        server.handle_request()
        server.give_back_when_quiet(time.monotonic())
        idle = time.monotonic() - server.last_used
        if args.idle_exit and idle >= args.idle_exit:
            log.info("idle for %ds; exiting to free the models", int(idle))
            logging.shutdown()
            # Skip interpreter teardown: CTranslate2 3.24 crashes freeing a CUDA model
            # at exit, which systemd would log as a failed unit.
            os._exit(0)
    drained = server.drain()
    log.info("stopping: %s", "requests drained" if drained else "requests cut at the drain limit")
    logging.shutdown()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
