"""Dictation into the chat composer (#2456): the browser listens, the draft only grows."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from chat_rows import tie, with_box
from public_copy import shipped

# How long a test waits on a thread it started. A passing run never waits this long; a
# loaded test host can stall one for seconds, and a shorter wait failed there (#5118).
THREAD_WAIT_S = 30

# A stand-in for the browser's speech recognition. Tests drive it through
# `window.__speech`: `emit([[text, isFinal], ...])` delivers every result so far,
# the way a real recognizer re-reports the whole session on each event.
_FAKE_RECOGNITION = """
(() => {
  const made = [];
  class FakeRecognition {
    constructor() { this.calls = []; made.push(this); }
    start() { this.calls.push('start'); }
    stop() { this.calls.push('stop'); this.ended = true; this.onend && this.onend(); }
    abort() { this.calls.push('abort'); this.ended = true; this.onend && this.onend(); }
  }
  // Current Chromium ships the unprefixed name too; replace both.
  window.SpeechRecognition = FakeRecognition;
  window.webkitSpeechRecognition = FakeRecognition;
  window.__speech = {
    made,
    last: () => made[made.length - 1],
    emit(pairs) {
      const results = pairs.map(([text, isFinal]) => {
        const r = [{ transcript: text, confidence: 0.9 }];
        r.isFinal = isFinal;
        return r;
      });
      this.last().onresult({ resultIndex: 0, results });
    },
    fail(error) { this.last().onerror({ error }); },
  };
})();
"""

_NO_RECOGNITION = """
for (const name of ['SpeechRecognition', 'webkitSpeechRecognition']) {
  delete window[name];
  Object.defineProperty(window, name, { value: undefined, configurable: true });
}
"""


async def test_both_composers_and_the_settings_page_offer_dictation(tmp_path):
    from test_inject import _web_app

    app = with_box(_web_app(tmp_path, max_message_chars=500), "codex:test:sid")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
        chat = (await client.get("/sessions/codex:test:sid")).text
        front = (await client.get("/")).text
        settings = (await client.get("/settings")).text
        globals_ = app.state.templates.env.globals
        globals_["host_speech"] = True
        english = (await client.get("/sessions/codex:test:sid")).text
        host_settings = (await client.get("/settings")).text

    assert "voice-log" not in chat
    # The chat page carries only its own composer: the new-chat form left it with its
    # chat list (#2603) and is checked on the front page below. New work's appears
    # only when the host has an issue board, so it is left out here and checked
    # against a fixed board below (#2464).
    outside_new_work = re.sub(
        r'<(details|dialog) class="new-chat new-work.*?</\1>', "", chat, flags=re.S
    )
    assert outside_new_work.count("data-speech-button") == 1
    assert 'class="speech-control"' in chat.split("data-chat-box", 1)[1]
    assert 'id="new-chat-message"' in front and "data-speech-button" in front
    assert "data-speech-lang-setting" in settings
    assert '<option value="fi-FI">Suomi</option>' in settings
    assert "composer_speech.js" in chat
    # Only the deck chat has 🎧; here 🎤 is dictation, through the host when it has a service.
    assert "data-host-speech" not in chat and "data-voice-start" not in english
    assert 'class="speech-control" data-host-speech' in english
    assert "speech model does the listening" in " ".join(host_settings.split())
    assert "speech model does the listening" not in " ".join(settings.split())


def test_the_chat_view_shows_a_mark_instead_of_the_voice_line():
    """The agent receives the voice-mode line; the person sees 🎧 in its place (#3401)."""
    from agentdeck.voice_lines import (
        OLD_VOICE_LINES,
        SHORT_ANSWER_LINE,
        UNHEARD_LINE,
        VOICE_LINE,
        VOICE_LINE_FI,
    )
    from agentdeck.web.render import card_preview, display_chat_message

    assert display_chat_message(f"Add a test\n\n{VOICE_LINE}") == "Add a test 🎧"
    # A reply may run to 6 sentences (#4115); a message from before that is still hidden.
    assert "at most 6 short spoken sentences" in VOICE_LINE
    # The note comes before any tool call (#4544); a 5-second line is still hidden.
    assert "before your first tool call, send one short sentence" in VOICE_LINE
    # Voice mode asks in speech, not in a question box (#4927).
    assert "Do not use your question tool" in VOICE_LINE
    # The deck chat's own lines ask one plain question, with no numbers (#6354); other
    # chats' lines still ask for numbered options, and the deck chat's old line is hidden.
    from agentdeck.voice_lines import (
        ASK_VOICE_LINE_FI,
        DECK_NEWS_LINE_FI,
        DECK_VOICE_LINE,
        DECK_VOICE_LINE_FI,
    )

    for deck in (DECK_VOICE_LINE, DECK_VOICE_LINE_FI, DECK_NEWS_LINE_FI, ASK_VOICE_LINE_FI):
        assert "numbering the options" not in deck and "Never number the choices" in deck
        assert "a plain yes to what you recommended is one" in deck
        assert display_chat_message(f"Lisää testi\n\n{deck}") == "Lisää testi 🎧"
    assert "numbering the options" in VOICE_LINE and "numbering the options" in VOICE_LINE_FI
    old_helper = "(Voice mode: open" + VOICE_LINE_FI.partition("then work. Open")[2]
    assert old_helper in OLD_VOICE_LINES
    # So is its line from while it could say six sentences in a conversation (#6415).
    six = "(Voice mode: open" + DECK_VOICE_LINE_FI.partition("then work. Open")[2]
    assert "at most 6" in six and six in OLD_VOICE_LINES and six != ASK_VOICE_LINE_FI
    # And the line that silenced what a Work did with their idea (#6502).
    from agentdeck.voice.chat import FOLLOW
    from agentdeck.voice_lines import (
        _BEFORE_NEW_WORK,
        _BEFORE_WORK_NEWS,
        NEW_WORK,
        WORK_NEWS,
    )

    assert "what a Work did because of something they said, or a question" in ASK_VOICE_LINE_FI
    assert WORK_NEWS in ASK_VOICE_LINE_FI and WORK_NEWS in FOLLOW
    assert WORK_NEWS not in _BEFORE_WORK_NEWS
    assert display_chat_message(f"Lisää testi\n\n{_BEFORE_WORK_NEWS}") == "Lisää testi 🎧"
    # And the line that silenced what comes of a Work they asked for, before other news.
    assert ASK_VOICE_LINE_FI.index(NEW_WORK) < ASK_VOICE_LINE_FI.index(WORK_NEWS)
    assert NEW_WORK not in _BEFORE_NEW_WORK
    assert display_chat_message(f"Lisää testi\n\n{_BEFORE_NEW_WORK}") == "Lisää testi 🎧"
    # And the line that ended a walk through what waits after each answer (#6567).
    from agentdeck.voice.chat import WALK
    from agentdeck.voice_lines import _BEFORE_WALK

    assert WALK in ASK_VOICE_LINE_FI and WALK in FOLLOW and WALK not in _BEFORE_WALK
    assert display_chat_message(f"Lisää testi\n\n{_BEFORE_WALK}") == "Lisää testi 🎧"
    five = (
        "(Voice mode: if this will take more than about 5 seconds, first send one short "
        'sentence starting "🔊" saying what you are starting, then work. Open your final '
        'reply with one paragraph starting "🔊" — at most 6 short spoken sentences, no '
        "code, paths or links; put everything else after it.)"
    )
    from agentdeck.voice_lines import _FINNISH

    five_fi = five[:-2] + "." + _FINNISH
    for old in (five, five_fi):
        assert old in OLD_VOICE_LINES
        assert old.replace("at most 6", "at most 3") in OLD_VOICE_LINES
    # A message sent before the line changed (#3407) still shows the mark.
    assert display_chat_message(f"Add a test\n\n{OLD_VOICE_LINES[0]}") == "Add a test 🎧"
    # The Finnish line asks for a Finnish answer and is hidden the same way (#3409).
    # It overrides a standing English rule (#3824) and covers question boxes (#3884).
    assert VOICE_LINE_FI.endswith("instruction to answer or write in English.)")
    assert "question tool" in VOICE_LINE_FI
    # It no longer asks to write the tool's boxes in Finnish (#4927); the line that did
    # is still hidden.
    assert "in your question tool" not in VOICE_LINE_FI
    assert VOICE_LINE[:-2] + "." + _FINNISH in OLD_VOICE_LINES
    for old_fi in OLD_VOICE_LINES[1:]:
        assert display_chat_message(f"Lisää testi\n\n{old_fi}") == "Lisää testi 🎧"
    assert display_chat_message(f"Lisää testi\n\n{VOICE_LINE_FI}") == "Lisää testi 🎧"
    assert display_chat_message(VOICE_LINE) == "🎧"
    assert card_preview(f"Add a test\n\n{VOICE_LINE}") == "Add a test 🎧"
    # Only a trailing line is the deck's own; a quoted one stays as written.
    quoted = f"Why does {VOICE_LINE} say that?"
    assert display_chat_message(quoted) == quoted
    # The line saying the person had not heard everything goes with it (#3520).
    unheard = UNHEARD_LINE.replace("{heard}", "“Shall I merge it?”")
    assert display_chat_message(f"Yes\n\n{unheard}\n\n{VOICE_LINE}") == "Yes 🎧"
    assert display_chat_message(f"Yes\n\n{unheard}") == f"Yes\n\n{unheard}"
    # A line sent before it asked for a repeat (#3771) is still hidden.
    old = unheard.split(". Do not take")[0] + (
        ". Do not take it as an answer to a question they have not heard; if it could be "
        "one, ask them first.)"
    )
    assert display_chat_message(f"Yes\n\n{old}\n\n{VOICE_LINE}") == "Yes 🎧"
    # A line from before #5139, which asked to say again all they needed, still hides.
    asked_again = unheard.split(". Do not take")[0] + (
        ". Do not take it as an answer to a question they have not heard; if it could be "
        "one, ask them first. What they have not heard is not read aloud to them later, so "
        "say again in your spoken opening what they need of it.)"
    )
    assert display_chat_message(f"Yes\n\n{asked_again}\n\n{VOICE_LINE}") == "Yes 🎧"
    # It now asks for no repeat but of what truly matters, even after a move on (#5139).
    assert "even when they heard most of it or their new words move on" in UNHEARD_LINE
    both = f"Yes\n\n{unheard}\n\n{SHORT_ANSWER_LINE}\n\n{VOICE_LINE_FI}"
    assert display_chat_message(both) == "Yes 🎧"
    # With 🎧 off a spoken yes or no carries the short-answer line alone (#3540).
    assert display_chat_message(f"Yes\n\n{SHORT_ANSWER_LINE}") == "Yes 🎧"
    # A question-box answer's line (#3876) is hidden too, and it holds no double quote,
    # which would break the CLI's "question"="answer" envelope the transcript parses.
    from agentdeck.providers.claude_code.transcripts import _askuserquestion_answer
    from agentdeck.voice_lines import ANSWER_LINE, ANSWER_LINE_FI, OLD_ANSWER_LINES

    assert "question tool" in ANSWER_LINE_FI
    assert "at most 6 short spoken" in ANSWER_LINE
    assert ANSWER_LINE.replace("at most 6", "at most 3") in OLD_ANSWER_LINES
    assert ANSWER_LINE_FI.replace("at most 6", "at most 3") in OLD_ANSWER_LINES
    for line in (ANSWER_LINE, ANSWER_LINE_FI, *OLD_ANSWER_LINES):
        result = (
            f'The user answered: "Ship it?"="Yes\n\n{line}". Read the answers carefully — '
            "they may request clarification, changes, or that you not proceed — and follow "
            "what they actually say."
        )
        assert display_chat_message(_askuserquestion_answer(result)) == "Ship it?: Yes 🎧"


def test_the_decks_own_messages_ask_for_a_spoken_answer_in_voice_mode():
    """While a talk is on in a chat, a message the deck sends it (a wake-on,
    say) carries the voice line, Finnish for an owner who always speaks it, so its
    reply is spoken and in the voice's language (#3875). A person's held message
    already has the page's line."""
    from agentdeck.deck_notices import notice_kind
    from agentdeck.voice_lines import (
        DECK_NEWS_LINE_FI,
        DECK_VOICE_LINE,
        VOICE_LINE,
        VOICE_LINE_FI,
        deck_line,
        without_voice_line,
    )

    text = "AgentDeck wake-on: pull request a/b#1 was merged."
    roomy = {"deck_chat": False, "too_long": lambda _text: False}
    assert deck_line("wake-on:7", text, voice_on=True, language="fi", **roomy) == VOICE_LINE_FI
    assert deck_line("work-event:7", text, voice_on=True, language="", **roomy) == VOICE_LINE
    assert deck_line("action-1", text, voice_on=True, language="fi", **roomy) == ""
    assert deck_line("wake-on:7", text, voice_on=False, language="fi", **roomy) == ""
    # The deck chat gets its own line, with no numbered options (#6354).
    deck = {**roomy, "deck_chat": True, "voice_on": True}
    assert deck_line("wake-on:7", text, language="fi", **deck) == DECK_NEWS_LINE_FI
    assert deck_line("wake-on:7", text, language="", **deck) == DECK_VOICE_LINE
    tight = {"deck_chat": False, "too_long": lambda sent: len(sent) > len(text) + 10}
    assert deck_line("wake-on:7", text, voice_on=True, language="fi", **tight) == ""
    # Its record still names it the deck's, with the line on the end.
    sent = f"{text}\n\n{VOICE_LINE_FI}"
    assert without_voice_line(sent) == text and without_voice_line(text) == text
    assert notice_kind(sent, {text: [("wake-on:7", None)]}) == "wake-on"


def _a_short_finnish_sentence_is_said_after_a_lead_in(module):
    """Alone it is garbled (#6412); a longer one is made as it was."""
    from types import SimpleNamespace

    assert module.with_sound_lengths(b"no such value") is None
    # field 7 (graph) { field 12 (output) { field 1 (name) } }
    name = b"/Ceil_output_0"
    model = b"..." + name + b"..." + name
    assert module.with_sound_lengths(model) == model + b"\x3a\x12\x62\x10\x0a\x0e" + name

    made = []

    def make(ids, syn_config=None, include_alignments=False):
        made.append(ids)
        # Each id lasts 1000 samples, whose value is its place in the sentence.
        audio = [place + 1 for place in range(len(ids)) for _ in range(1000)]
        return (audio, [1000] * len(ids)) if include_alignments else audio

    voice = SimpleNamespace(
        config=SimpleNamespace(sample_rate=22050),
        phonemize=lambda text: [list(text)],
        phonemes_to_ids=lambda sounds: [1, 0, *(i for s in sounds for i in (ord(s), 0)), 2],
        phoneme_ids_to_audio=make,
    )
    module.lead_in_short_sentences(voice, "ab.")
    before = [1, 0, 97, 0, 98, 0, 46, 0, 32, 0]
    short = voice.phonemes_to_ids("Moro!")
    audio = voice.phoneme_ids_to_audio(short, "pace")
    assert made == [before + short[2:]]
    kept = int(module.LEAD_PAUSE_S * 22050)
    assert len(audio) == kept + 1000 * len(short[2:])  # nothing of the lead-in but its pause
    assert audio[0] == 0 and audio[kept] == len(before) + 1

    limit = module.SHORT_PHONEMES
    for sounds, lead in ((limit, before), (limit + 1, [])):
        ids = voice.phonemes_to_ids("m" * sounds)
        voice.phoneme_ids_to_audio(ids)
        assert made[-1] == (lead + ids[2:] if lead else ids)


def _speech_server(socket_path):
    """``scripts/speech_server.py``'s HTTP side on ``socket_path``, with stand-in models."""
    import importlib.util
    import socket
    import threading
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "speech_server.py"
    spec = importlib.util.spec_from_file_location("speech_server", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Audio ending in ``T`` is talk (#4645).
    module.read_wav = lambda data: data
    module.speech_spans = lambda data: [{"start": 0, "end": 9}] if data.endswith(b"T") else []

    class FakeSpeech:
        said = []
        previous = []
        hints = []
        owners = []
        logprob = -0.2

        def transcribe(self, data, previous="", only="", hint="", owner=False, mic=""):
            self.hints.append(hint)
            self.owners.append((owner, mic))
            if not data.startswith(b"RIFF"):
                raise ValueError("expected 16-bit PCM")
            self.previous.append(previous + only.upper())
            # Audio ending in ``A`` says "Alexa" (#4372).
            text = "Alexa, uuni pois." if data.endswith(b"A") else "hei maailma"
            if data.endswith(b"G") and hint:  # its name, written only because it is expected
                text = "Alexa."
            # Let go of by its voice it has a score, by its loudness alone none (#5628).
            other = {"text": "joo", "score": 0.1 if data.endswith(b"A") else None}
            whisper = "hei maa ilma"
            if data.endswith(b"L"):  # its name, lost to the other recognizer's words
                text, whisper = "I'll exhaust.", "Aleksa."
            return {"text": text, "dropped_voice": [other],
                    "language": "fi", "seconds": 0.1, "snr_db": 21.5,
                    "engine": "whisper", "speech_s": 0.84, "whisper": whisper,
                    "logprob": self.logprob,
                    "segments": [{"text": "hei", "unsure": False},
                                 {"text": "maailma", "unsure": True}, "x", {"text": 3}]}

        def say(self, text, language, name="", speed=1.0):
            self.said.append((text, language, name, speed))
            return b"RIFF-wav"

        def status(self):
            return {"engine": "parakeet", "loaded": False}

        def warm(self):
            self.warmed += 1

        def voice_request(self, starting=False):
            self.voiced.append(starting)

    FakeSpeech.warmed = 0
    FakeSpeech.voiced = []

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(socket_path))
    sock.listen(4)
    server = module.SpeechServer(sock, FakeSpeech())
    serve = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serve.daemon = True
    serve.start()
    server.module = module
    return server


def _wake_server(socket_path):
    """``scripts/wake_server.py``'s HTTP side on ``socket_path``, with a stand-in
    detector: a phrase whose audio ends in ``J`` wakes it (#3476), and so does one
    ending ``JT``, the name with speech for the speech service's ``/talk`` (#5001)."""
    import importlib.util
    import socket
    import sys
    import threading
    from pathlib import Path

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    if "speech_server" not in sys.modules:
        spec = importlib.util.spec_from_file_location("speech_server", scripts / "speech_server.py")
        sys.modules["speech_server"] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules["speech_server"])
    spec = importlib.util.spec_from_file_location("wake_server", scripts / "wake_server.py")
    module = sys.modules["wake_server"] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class FakeDetector:
        thresholds = []
        words = []

        def wake(self, data, threshold, word="jarvis"):
            self.thresholds.append(threshold)
            self.words.append(word)
            woken = data.rstrip(b"T").endswith((b"J", b"A", b"L", b"G"))
            return {"woken": woken, "score": 0.9 if woken else 0.05,
                    "speech_after": data.endswith(b"AA")}

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(socket_path))
    sock.listen(4)
    server = module.WakeServer(sock, FakeDetector())
    serve = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    serve.daemon = True
    serve.start()
    return server


@shipped("scripts/speech_server.py", "scripts/wake_server.py")
async def test_speech_routes_pass_audio_to_the_host_service_and_back(tmp_path):
    """A phrase reaches the host service and its words come back with the language heard;
    no service, or a dead one, is a 503 the page falls back on; another site cannot use it
    (#3409). A talk's wake counts as the settings say."""
    from types import SimpleNamespace
    from unittest import mock

    from fastapi import FastAPI

    from agentdeck.config import AppConfig
    from agentdeck.web import routes_speech
    from agentdeck.web.routes_speech import router

    # The routes alone: a whole deck app costs this test its time budget.
    app = FastAPI()
    app.include_router(router)
    app.state.config = AppConfig()
    speech = app.state.config.speech
    speech.wake_log_dir = str(tmp_path / "wake")
    server = _speech_server(tmp_path / "s.sock")
    waker = _wake_server(tmp_path / "w.sock")
    url, wav = "/api/speech/transcribe", b"RIFF....WAVE"
    deck = SimpleNamespace(app=app, query_params={})

    async def woke(word, sound, threshold=None):
        return await routes_speech.wake_check(deck, word, sound, threshold)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
            assert (await client.post(url, content=wav)).status_code == 503
            assert (await client.get("/api/speech/status")).status_code == 503
            speech.socket = str(tmp_path / "s.sock")
            # Whether a slow phrase is waiting on the model loading (#3722).
            assert (await client.get("/api/speech/status")).json() == {"loaded": False}
            cross = await client.post(url, content=wav, headers={"sec-fetch-site": "cross-site"})
            assert cross.status_code == 403
            assert (await client.post(url, content=b"")).status_code == 400
            assert (await client.post(url, content=b"not audio")).status_code == 503
            # The language heard last rides along; anything else is not passed on.
            heard = (await client.post(url + "?language=fi", content=wav)).json()
            assert heard == {"text": "hei maailma", "language": "fi"}
            await client.post(url + "?language=x%26y", content=wav)
            # Pinned, the host transcribes in that language whatever was heard last (#3417).
            speech.language = "en"
            assert (await client.post(url + "?language=fi", content=wav)).json()["language"] == "en"
            assert server.speech.previous == ["fi", "", "EN"]
            speech.language = "auto"
            assert not (tmp_path / "kept").exists()
            # What the old voice mode's name check kept goes after 30 days, kept phrases or not.
            (tmp_path / "wake").mkdir()
            for name, days in (("a.wav", 31), ("wake-log.jsonl", 31), ("b.wav", 29)):
                (tmp_path / "wake" / name).write_bytes(b"RIFF")
                os.utime(tmp_path / "wake" / name, (time.time() - days * 86400,) * 2)
            await client.post(url, content=wav)
            assert [path.name for path in (tmp_path / "wake").iterdir()] == ["b.wav"]

            # Kept phrases for the speech bench (#3499, #3934): sound and words go together
            # past their days.
            speech.keep_audio_days = 7
            speech.keep_audio_dir = str(tmp_path / "kept")
            (tmp_path / "kept").mkdir()
            old = tmp_path / "kept/old.wav"
            old.write_bytes(b"RIFF")
            os.utime(old, (time.time() - 8 * 86400,) * 2)
            (tmp_path / "kept/kept.jsonl").write_text(
                json.dumps({"at": time.time() - 7 * 86400 - 60, "id": "gone"}) + "\n"
                + json.dumps({"at": time.time() - 7 * 86400 + 60, "id": "stays"}) + "\n"
            )
            await client.post(url + "?source=dictation&mic=" + "m" * 90, content=wav)
            stays, kept = map(json.loads, (tmp_path / "kept/kept.jsonl").read_text().splitlines())
            assert stays["id"] == "stays"
            assert [path.stem for path in (tmp_path / "kept").glob("*.wav")] == [kept["id"]]
            assert (kept["source"], kept["engine"], kept["snr_db"], kept["mic"]) == (
                "dictation", "whisper", 21.5, "m" * 80
            )
            assert (kept["text"], kept["whisper"]) == ("hei maailma", "hei maa ilma")
            # A folder it cannot write to costs the phrase nothing.
            speech.keep_audio_dir = str(tmp_path / "kept/kept.jsonl")
            assert (await client.post(url, content=wav)).json()["text"] == "hei maailma"

            # "Alexa" counts only when speech recognition hears the name too (#4372), and
            # whoever confirms it may ask with a lower score; "Hey Jarvis" needs speech (#5001).
            speech.wake_socket = str(tmp_path / "w.sock")
            speech.wake_threshold, speech.wake_thresholds = 0.6, {"alexa": 0.9}
            assert await woke("alexa", b"RIFF..x") == (False, False)
            assert await woke("alexa", b"RIFF..J") == (False, False)
            assert await woke("alexa", b"RIFF..A", 0.5) == (True, False)
            assert await woke("alexa", b"RIFF..AA") == (True, True)
            assert await woke("jarvis", b"RIFF..JT", 0.5) == (True, False)
            assert server.speech.hints[-3:] == ["Alexa"] * 3
            assert waker.detector.thresholds == [0.9, 0.9, 0.5, 0.9, 0.6]
            assert waker.detector.words == ["alexa"] * 4 + ["jarvis"]
            # The detector unsure (it scores 0.9), recognition is not told the name to expect.
            speech.wake_thresholds = {"alexa": 0.95}
            assert await woke("alexa", b"RIFF..A", 0.5) == (True, False)
            assert await woke("alexa", b"RIFF..J", 0.5) == (False, False)
            assert server.speech.hints[-2:] == ["", ""]
            assert await woke("alexa", b"RIFF..L", 0.5) == (True, False)
            speech.wake_thresholds = {"alexa": 0.9}
            # Told the name and barely sure of it, recognition is asked again untold (#7033);
            # surer, or from a service that does not say how sure, one look is enough.
            for logprob, sound, wakes, asked in (
                (-0.99, b"RIFF..G", False, ["Alexa", ""]),
                (-0.99, b"RIFF..AA", True, ["Alexa", ""]),
                (-0.99, b"RIFF..J", False, ["Alexa"]),
                (-0.9, b"RIFF..G", True, ["Alexa"]),
                (None, b"RIFF..G", True, ["Alexa"]),
            ):
                server.speech.logprob = logprob
                server.speech.hints.clear()
                assert await woke("alexa", sound, 0.5) == (wakes, sound.endswith(b"AA"))
                assert server.speech.hints == asked
            # The second look fails: the name was not heard.
            server.speech.logprob = -0.99
            once = [routes_speech._forward] * 2 + [
                mock.AsyncMock(side_effect=routes_speech.HTTPException(503))
            ]
            with mock.patch.object(
                routes_speech, "_forward", lambda *args, **kw: once.pop(0)(*args, **kw)
            ):
                assert await woke("alexa", b"RIFF..AA", 0.5) == (False, False)
            assert once == []
            # The check's 1 s bound, widened: a loaded test host can stall the fake service.
            with mock.patch.object(routes_speech, "WAKE_SPEECH_TIMEOUT_S", THREAD_WAIT_S):
                assert await woke("jarvis", b"RIFF..J") == (False, False)

            # A service that cannot be reached confirms no "Alexa", but lets "Hey Jarvis"
            # wake unchecked, as does one too slow or with an odd answer.
            speech.socket = str(tmp_path / "gone.sock")
            assert (await client.post(url, content=wav)).status_code == 503
            assert (await client.get("/api/speech/status")).status_code == 503
            assert await woke("alexa", b"RIFF..A") == (False, False)
            assert await woke("jarvis", b"RIFF..J") == (True, False)

            async def stuck(*args, **kwargs):
                await asyncio.sleep(5)

            with (
                mock.patch.object(routes_speech, "_forward", stuck),
                mock.patch.object(routes_speech, "WAKE_SPEECH_TIMEOUT_S", 0.01),
            ):
                assert await routes_speech._speech_in(deck, b"RIFF..J") is None
            for body in (["speech"], {}, {"speech": None}):
                odd = mock.AsyncMock(return_value=httpx.Response(200, json=body))
                with mock.patch.object(routes_speech, "_forward", odd):
                    assert await routes_speech._speech_in(deck, b"RIFF..J") is None
    finally:
        for one in (server, waker):
            one.shutdown()
            one.server_close()


@shipped("scripts/speech_server.py")
async def test_dictation_is_heard_with_the_owner_check_except_at_a_kiosk(tmp_path):
    """The deck asks for the owner check (#5126) with the microphone that heard the phrase;
    never on a kiosk page, which the whole family talks to."""
    from fastapi import FastAPI

    from agentdeck.config import AppConfig
    from agentdeck.web.routes_speech import router

    app = FastAPI()
    app.include_router(router)
    app.state.config = AppConfig()
    app.state.config.speech.socket = str(tmp_path / "s.sock")
    server = _speech_server(tmp_path / "s.sock")
    headset = "&mic=" + quote("Bluetooth headset · call")
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
            for query in ("?source=dictation" + headset, "?kiosk=1" + headset, ""):
                reply = await client.post("/api/speech/transcribe" + query, content=b"RIFF..AA")
                assert reply.status_code == 200
    finally:
        server.shutdown()
        server.server_close()
    assert server.speech.owners == [
        (True, "Bluetooth headset · call"), (False, ""), (True, "")
    ]


@shipped("scripts/speech_server.py", "scripts/wake_server.py")
def test_the_speech_service_hears_and_reads_with_its_models(tmp_path):
    """What ``scripts/speech_server.py`` does around its models: the words it drops, which
    engine hears a phrase, warming, and the memory it gives back."""
    import sys
    import threading
    from types import SimpleNamespace
    from unittest import mock

    from agentdeck.config import SpeechConfig

    server = _speech_server(tmp_path / "s.sock")
    server.shutdown()
    server.server_close()
    # Whisper's made-up closing lines and segments it rates as no speech are dropped.
    phantom = server.module.is_phantom

    def segment(text, no_speech=0.0, logprob=-0.2):
        return type("S", (), {"text": text, "no_speech_prob": no_speech, "avg_logprob": logprob})

    assert phantom(segment(" Thanks for watching, and I'll see you in the next video."))
    assert phantom(segment(" Tarkista lokit.", no_speech=0.9, logprob=-0.9))
    assert not phantom(segment(" Tarkista lokit."))
    # A short word a person may really say is dropped only when Whisper doubted it.
    assert phantom(segment(" Thank you.", no_speech=0.3))
    assert phantom(segment(" Mm-hmm.", logprob=-0.8))
    assert not phantom(segment(" Thank you.", no_speech=0.02, logprob=-0.2))
    assert not phantom(segment(" You?", no_speech=0.05, logprob=-0.3))
    # Hums are never an answer, however sure Whisper was (#3439); short words are.
    assert phantom(segment(" MMM!"))
    assert phantom(segment(" Hmm, uh..."))
    assert phantom(segment(" Ööh."))
    assert not phantom(segment(" Mm-hmm."))
    assert not phantom(segment(" Mm hmm."))
    assert phantom(segment(" Mm, mm."))
    assert not phantom(segment(" Ei."))
    assert not phantom(segment(" Stop!"))
    assert not phantom(segment(" Um, yes."))
    # The Parakeet engine (#3509) keeps the text checks only, and needs no language:
    # it replies with the pinned one, else the one heard last.
    module = server.module
    assert module.is_phantom_text("See you in the next video!") and module.is_phantom_text("Hmm.")
    assert not module.is_phantom_text("Thank you.") and not module.is_phantom_text("Mm-hmm.")
    config = tmp_path / "config.toml"
    config.write_text(
        '[speech]\nengine = "parakeet"\nparakeet_model = "/m/orukeet"\n'
        'whisper_model = "large-v3-turbo"\nwhisper_beam = 1\nwhisper_prompt = ""\n'
    )
    assert module.configured_engine(str(config)) == {
        "engine": "parakeet", "parakeet_model": "/m/orukeet",
        "whisper_model": "large-v3-turbo", "whisper_beam": 1, "whisper_prompt": "",
    }
    assert module.configured_engine(str(tmp_path / "none.toml")) == {}
    assert module.PARAKEET_MODEL == SpeechConfig().parakeet_model
    assert module.WHISPER_MODEL == SpeechConfig().whisper_model
    assert module.WHISPER_BEAM == SpeechConfig().whisper_beam
    assert module.WHISPER_PROMPT == SpeechConfig().whisper_prompt
    args = type("A", (), {"engine": "parakeet", "parakeet_model": "/m/orukeet", "idle_exit": 300})
    host = module.Speech(args)
    host.parakeet = lambda speech: {1: "Tee siitä commit ja pushaa se.", 2: "Thanks for watching."}[
        len(speech)
    ]
    real = (module.read_wav, module.speech_only, module.speech_spans)
    module.read_wav = lambda data: data
    module.speech_only = lambda samples: samples or None
    module.speech_spans = lambda samples: []
    try:
        assert host.transcribe([1], "fi", "en")["text"] == "Tee siitä commit ja pushaa se."
        assert host.transcribe([1], "fi", "en")["language"] == "en"
        assert host.transcribe([1], "fi")["language"] == "fi"
        assert [host.transcribe([1, 2], "xx")[key] for key in ("text", "language")] == ["", "en"]
        with mock.patch.object(module, "snr_db", lambda _samples, _spans: 21.5):
            assert host.transcribe([1], "fi")["snr_db"] == 21.5  # also with no owner check
        assert host.transcribe([], "fi") == {
            "text": "", "language": "fi", "seconds": 0.0, "snr_db": None,
            "speech_s": 0.0, "engine": "parakeet",
        }
        module.speech_spans = lambda samples: []
        module.gpu_mib = lambda: None
        assert (host.status()["engine"], host.status()["loaded"]) == ("parakeet", True)
        # Whisper names the parts it doubted, so voice mode can mark them (#3817).
        host.args.engine, host.args.beam, host.args.prompt = "whisper", 1, ""
        # Parakeet's second opinion on short phrases has its own part below (#5134).
        module.SECOND_OPINION_S = 0.0

        def said(text, logprob, temperature=0.0):
            return SimpleNamespace(
                text=text, no_speech_prob=0.0, avg_logprob=logprob, temperature=temperature
            )

        heard_segments = [said(" Tee issue.", -0.2), said(" Igu su aseto sorriva.", -0.73)]
        asked = {}

        def whisper_hears(*_, **options):
            asked.update(options)
            return heard_segments, None

        word_tokens = SimpleNamespace(
            encode=lambda text, **_: SimpleNamespace(ids=text.split())
        )
        host.whisper = SimpleNamespace(transcribe=whisper_hears, hf_tokenizer=word_tokens, wrote=0)
        doubted = host.transcribe([1], "", "fi")
        # How much Whisper may write follows the length of the trimmed speech (#4669):
        # a try on an unclear sound may not run on; a long phrase is not cut.
        assert asked["max_new_tokens"] == 40
        assert [module.write_limit(s) for s in (2.3, 17, 17.1, 60)] == [43, 190, None, None]
        # CTranslate2 writes half of the prompt and the number together.
        assert module.max_new_tokens(host.whisper, 43, "") == 86
        assert module.max_new_tokens(host.whisper, 43, "one two", "Alexa") == 83
        assert module.max_new_tokens(host.whisper, 20, "word " * 300) == 20
        assert module.max_new_tokens(host.whisper, None, "one") is None
        with mock.patch.object(module, "speech_only", lambda _: [0] * 32000):
            host.transcribe([1], "", "fi")
            assert asked["max_new_tokens"] == 80  # 2 s: 40 tokens, no prompt
        # An output cut at the limit is a loop: each segment it was split into is doubted,
        # and a fragment of them dropped. Two outputs of a phrase are told apart.
        outputs = iter([20, 19, 21, 5])
        host.whisper.generate_with_fallback = lambda: (
            SimpleNamespace(sequences_ids=[[0] * next(outputs)]), -0.1, 0.0, 1.0
        )
        module.watch_output(host.whisper)

        def split(*_, **__):
            def segments():
                host.whisper.generate_with_fallback()
                yield from (said(" Na na.", -0.1), said(" na.", -0.1))

            return segments(), None

        host.whisper.transcribe = split
        assert host.transcribe([1], "", "fi")["text"] == ""  # 20 of 20 tokens
        assert host.transcribe([1], "", "fi")["text"] == "Na na. na."

        def two_outputs(*_, **__):
            def segments():
                host.whisper.generate_with_fallback()
                yield from (said(" Na na.", -0.1), said(" na.", -0.1))
                host.whisper.generate_with_fallback()
                yield said(" Hei.", -0.1)

            return segments(), None

        host.whisper.transcribe = two_outputs
        mixed = host.transcribe([1], "", "fi")
        assert [part["unsure"] for part in mixed["segments"]] == [True, True, False]
        host.whisper.transcribe, host.whisper.wrote = whisper_hears, 0
        assert (doubted["text"], doubted["segments"]) == (
            "Tee issue. Igu su aseto sorriva.",
            [{"text": "Tee issue.", "unsure": False},
             {"text": "Igu su aseto sorriva.", "unsure": True}],
        )
        assert doubted["logprob"] == -0.73  # its least sure part, for the wake check (#7033)
        # Forced to Finnish, Whisper still wrote Icelandic; Parakeet hears it (#3925).
        heard_segments = [said(" Njóti, þetta var svona.", -0.91)]
        with mock.patch.object(module, "SHORT_SPEECH_S", 0.0):
            drifted = host.transcribe([1], "", "fi")
        assert (drifted["text"], drifted["language"]) == ("Tee siitä commit ja pushaa se.", "fi")
        # In a fragment it is noise, dropped rather than heard again (#3934).
        heard_segments = [said(" Ningún.", -0.68)]
        fragment = host.transcribe([1], "", "fi")
        assert (fragment["text"], fragment["segments"], fragment["engine"]) == ("", [], "whisper")
        assert fragment["speech_s"] == 0.0
        # Only with Finnish pinned: English-pinned and auto requests still hear it
        # again (#3934 review).
        assert host.transcribe([1], "", "en")["engine"] == "parakeet"
        assert host.transcribe([1], "fi")["engine"] == "parakeet"
        # A fragment Whisper heard only on a retry is noise with Finnish pinned (#4020);
        # one it was sure of at once, or retried in part, is kept, as is a retried
        # phrase with a second of speech, and one heard with English pinned.
        heard_segments = [said(" Let's go.", -1.3, 1.0)]
        retried = host.transcribe([1], "", "fi")
        assert (retried["text"], retried["segments"], "retried" in retried) == ("", [], False)
        assert host.transcribe([1], "", "en")["text"] == "Let's go."
        with mock.patch.object(module, "SHORT_SPEECH_S", 0.0):
            assert host.transcribe([1], "", "fi")["text"] == "Let's go."
        heard_segments = [said(" Set.", -0.41)]
        assert host.transcribe([1], "", "fi")["text"] == "Set."
        heard_segments = [said(" Niinku.", -0.69)]
        assert host.transcribe([1], "", "fi")["text"] == "Niinku."
        heard_segments = [said(" Niin kuin", -0.5), said(" se.", -1.1, 0.2)]
        assert host.transcribe([1], "", "fi")["text"] == "Niin kuin se."
        heard_segments = [said(" Thanks for watching.", -1.2, 1.0), said(" Seis.", -0.3)]
        assert host.transcribe([1], "", "fi")["text"] == "Seis."
        # The kept phrase names the engine that heard it, the fallback included (#3934).
        assert (doubted["engine"], drifted["engine"]) == ("whisper", "parakeet")
        heard_segments = [said(" Café, Müller, šakki ja 3.14 €.", -0.2)]
        assert host.transcribe([1], "", "fi")["text"] == "Café, Müller, šakki ja 3.14 €."
        # A hint reaches Whisper as a word to expect, and no hint as nothing.
        told = []
        host.whisper = SimpleNamespace(
            transcribe=lambda *_, **kw: (told.append(kw.get("hotwords")) or heard_segments, None),
            hf_tokenizer=word_tokens,
            wrote=0,
        )
        host.transcribe([1], "", "fi", hint="Alexa")
        host.transcribe([1], "", "fi")
        assert told == ["Alexa", None]
        # A short pinned-Finnish phrase gets Parakeet's words too (#5134): they win when
        # Whisper was unsure, or wrote more words that are not Finnish. Odds as wordfreq
        # gives them: Finnish text holds English, so "then" has Finnish odds too.
        module.SECOND_OPINION_S = 3.0
        odds = {("guruya", "fi"): 0.0, ("then", "fi"): 3.51, ("then", "en"): 6.07,
                ("data", "fi"): 4.47, ("data", "en"): 5.34, ("issuen", "fi"): 0.0}
        module._FREQUENCY["zipf"] = lambda word, lang: odds.get(
            (word, lang), 5.0 if lang == "fi" else 0.0
        )
        asked_parakeet = []
        hears = host.parakeet
        parakeet_empty = []

        def parakeet_asked(speech):
            asked_parakeet.append(1)
            return "" if parakeet_empty else hears(speech if len(speech) < 3 else [1])

        host.parakeet = parakeet_asked
        parakeet_says = "Tee siitä commit ja pushaa se."
        heard_segments = [said(" Maha Guruya.", -0.45)]
        second = host.transcribe([1], "", "fi")
        assert (second["text"], second["whisper"], len(asked_parakeet)) == (
            parakeet_says, "Maha Guruya.", 1
        )
        # A wake check keeps Whisper's words: Parakeet is not told the word to expect.
        assert host.transcribe([1], "", "fi", hint="Alexa")["text"] == "Maha Guruya."
        assert len(asked_parakeet) == 1
        heard_segments = [said(" Now then.", -0.3)]
        assert host.transcribe([1], "", "fi")["engine"] == "parakeet"
        heard_segments = [said(" Niinku.", -0.69)]
        assert host.transcribe([1], "", "fi")["text"] == parakeet_says
        # Finnish words stand, a common one English uses more too, and a prompt term
        # with a Finnish ending; Parakeet was asked and lost.
        host.args.prompt = "pull request, issue"
        terms = module.prompt_terms(host.args.prompt)
        assert terms == ("pull request", "issue")
        assert module.not_finnish("Pull-requestin issuen", module._FREQUENCY["zipf"]) == 1
        assert module.not_finnish("Pull requestin issuen", module._FREQUENCY["zipf"], terms) == 0
        heard_segments = [said(" Data muuten.", -0.2), said(" Tee issuen.", -0.1)]
        kept_whisper = host.transcribe([1], "", "fi")
        assert (kept_whisper["text"], kept_whisper["engine"]) == (
            "Data muuten. Tee issuen.", "whisper"
        )
        assert len(asked_parakeet) == 4
        # A fragment Whisper heard only on a retry is noise, unless every word Parakeet
        # hears in it is Finnish: a "Kyllä." came as "Kiula." and was lost (#6103).
        parakeet_words = []
        host.parakeet = lambda _speech: parakeet_words.pop()
        heard_segments = [said(" Kiula.", -1.3, 1.0)]
        for words, kept in (("Kyllä.", "Kyllä."), ("Then.", ""), ("Kyllä then.", ""), ("", "")):
            parakeet_words.append(words)
            assert host.transcribe([1], "", "fi")["text"] == kept
        assert host.transcribe([1], "", "fi")["text"] == ""  # it failed: dropped, as before
        assert host.transcribe([1], "", "fi", hint="Alexa")["text"] == ""
        host.parakeet = parakeet_asked
        # Asked just under 3 s of speech; not at 3 s, nor with English pinned or auto.
        heard_segments = [said(" Maha Guruya.", -0.45)]
        under = host.transcribe([1] * 47840, "", "fi")
        assert (under["speech_s"], under["text"]) == (2.99, parakeet_says)
        assert len(asked_parakeet) == 5
        at_limit = host.transcribe([1] * 48000, "", "fi")
        assert (at_limit["speech_s"], at_limit["text"]) == (3.0, "Maha Guruya.")
        assert host.transcribe([1], "", "en")["text"] == "Maha Guruya."
        host.whisper.detect_language = lambda speech: (None, None, [("fi", 0.9), ("en", 0.1)])
        auto = host.transcribe([1], "")
        assert (auto["text"], auto["engine"]) == ("Maha Guruya.", "whisper")
        assert len(asked_parakeet) == 5
        # Parakeet hearing nothing wins too, Whisper's words kept beside it, whether
        # Whisper was unsure or wrote words that are not Finnish.
        parakeet_empty.append(1)
        for words in (" Niinku.", " Now then."):
            heard_segments = [said(words, -0.69 if words == " Niinku." else -0.3)]
            nothing = host.transcribe([1], "", "fi")
            assert (nothing["text"], nothing["engine"], nothing["whisper"]) == (
                "", "parakeet", words.strip()
            )
        parakeet_empty.clear()
        assert len(asked_parakeet) == 7
        heard_segments = [said(" Maha Guruya.", -0.45)]
        # Parakeet on the CPU takes over a second: asked only when Whisper is unsure.
        host.parakeet_device = "cpu"
        assert host.transcribe([1], "", "fi")["text"] == "Maha Guruya."
        heard_segments = [said(" Niinku.", -0.69)]
        assert host.transcribe([1], "", "fi")["text"] == parakeet_says
        host.parakeet_device = ""
        # Without wordfreq, Whisper's doubt alone decides.
        module._FREQUENCY["zipf"] = None
        heard_segments = [said(" Maha Guruya.", -0.45)]
        assert host.transcribe([1], "", "fi")["text"] == "Maha Guruya."
        assert len(asked_parakeet) == 8

        # Parakeet failing leaves Whisper's words.
        def parakeet_breaks(speech):
            raise RuntimeError("CUDA failed")

        host.parakeet = parakeet_breaks
        heard_segments = [said(" Niinku.", -0.69)]
        assert host.transcribe([1], "", "fi")["text"] == "Niinku."
        host.parakeet, host.args.prompt = hears, ""
        del module._FREQUENCY["zipf"]
        # Whisper on the card falls back to Parakeet for a phrase it cannot hear, and
        # for every phrase once it failed to load (#3517).
        host.args.engine = "whisper"

        def broken(*_):
            raise RuntimeError("CUDA failed with error out of memory")

        host.transcribe_whisper = broken
        assert host.transcribe([1], "fi")["text"] == "Tee siitä commit ja pushaa se."
        host.whisper_failed = "no CUDA-capable device is detected"
        host.transcribe_whisper = None  # never called again
        assert host.transcribe([1], "fi")["text"] == "Tee siitä commit ja pushaa se."
        assert host.status()["whisper_failed"] == "no CUDA-capable device is detected"
    finally:
        module.read_wav, module.speech_only, module.speech_spans = real
        module.SECOND_OPINION_S = 3.0
        module._FREQUENCY.pop("zipf", None)
    # The noise reading kept beside each phrase (#3934): loud speech over quiet room
    # reads high, speech as loud as the room about 0 dB, too little room none.
    quarter = module.SAMPLE_RATE // 4
    room, loud = [0.01, -0.01] * quarter, [0.5, -0.5] * (quarter // 2)
    said = {"start": len(room), "end": len(room) + quarter}
    assert module.snr_db(room + loud, [said]) == 34.0
    assert module.snr_db(loud + loud, [{"start": 0, "end": quarter}]) == 0.0
    assert module.snr_db(loud, [{"start": 0, "end": quarter}]) is None
    # A warm-up loads the engine a phrase would use, Parakeet once Whisper fails to
    # load, and a second warm-up while one runs starts nothing (#3766).
    args.engine = "whisper"
    args.device, args.model = "cuda", "large-v3-turbo"
    cold = module.Speech(args)
    loads = []

    def no_card(device):  # CUDA failing as the card is probed, before the model
        loads.append("whisper")
        raise RuntimeError("no CUDA-capable device is detected")

    def parakeet():
        # Loaded outside the recognition lock: Whisper's phrases do not wait (#4668).
        assert not cold.recognition_lock.locked()
        loads.append("parakeet")
        return lambda speech: "hei"

    cold.load_parakeet = parakeet
    fake_whisper = SimpleNamespace(WhisperModel=None)
    with (
        mock.patch.object(module, "compute_type", no_card),
        mock.patch.dict(sys.modules, {"faster_whisper": fake_whisper}),
    ):
        with cold.recognition_lock:  # a phrase being heard: the warm-up waits for it
            cold.warm()
            first = cold.warming
            cold.warm()
            assert cold.warming is first and loads == []
            # Piper reads while a phrase is heard: the two do not share a lock.
            voice = SimpleNamespace(
                config=SimpleNamespace(length_scale=1.0),
                synthesize_wav=lambda text, out, syn_config: (
                    out.setparams((1, 2, 22050, 0, "NONE", "")), out.writeframes(b"\0\0")
                ),
            )
            cold.voices["fi_FI-harri-medium"] = voice
            piper = SimpleNamespace(SynthesisConfig=lambda length_scale: None)
            with mock.patch.dict(sys.modules, {"piper": piper}):
                assert cold.say("Hei.", "fi").startswith(b"RIFF")
        first.join(THREAD_WAIT_S)
    assert loads == ["whisper", "parakeet"] and cold.parakeet is not None
    assert cold.whisper_failed == "no CUDA-capable device is detected"
    cold.warm()
    assert cold.warming is first
    # With Whisper on the card, a warm-up loads Parakeet too, for a phrase Whisper
    # writes in another language (#3925).
    # A phrase Whisper wrote in another language while that load runs waits for it
    # rather than loading a second Parakeet.
    warm = module.Speech(args)
    warm.load_whisper = lambda: setattr(warm, "whisper", object())
    loading, finish, spares = threading.Event(), threading.Event(), []

    def slow_parakeet():
        spares.append(1)
        loading.set()
        finish.wait(2 * THREAD_WAIT_S)
        return lambda speech: "Tee siitä issue."

    warm.load_parakeet = slow_parakeet

    class Watched:  # the Parakeet lock, noting when a second caller waits on it
        def __init__(self):
            self.lock, self.contended = threading.Lock(), threading.Event()

        def __enter__(self):
            if not self.lock.acquire(blocking=False):
                self.contended.set()
                self.lock.acquire()

        def __exit__(self, *_):
            self.lock.release()

    warm.parakeet_lock = Watched()
    warm.transcribe_whisper = lambda *_: {"text": "Njóti, þetta.", "language": "fi"}
    warm.warm()
    assert loading.wait(THREAD_WAIT_S)
    heard = {}
    with (
        mock.patch.object(module, "read_wav", lambda data: data),
        mock.patch.object(module, "speech_only", lambda samples: samples),
    ):
        phrase = threading.Thread(target=lambda: heard.update(warm.transcribe([1], "", "fi")))
        phrase.start()
        deadline = time.monotonic() + THREAD_WAIT_S
        while not warm.parakeet_lock.contended.is_set() and len(spares) < 2:
            assert time.monotonic() < deadline
            time.sleep(0.005)
        finish.set()
        phrase.join(THREAD_WAIT_S)
        assert not phrase.is_alive()
    warm.warming.join(THREAD_WAIT_S)
    assert heard["text"] == "Tee siitä issue." and spares == [1] and not warm.whisper_failed
    # While Parakeet hears one phrase, another is heard by Whisper at once, and a second
    # for Parakeet waits its turn (#4668).
    both = module.Speech(args)
    hearing, finish, running, most = threading.Event(), threading.Event(), [], []

    def slow_spare(speech):
        running.append(1)
        most.append(len(running))
        hearing.set()
        finish.wait(2 * THREAD_WAIT_S)
        running.pop()
        return "Tee siitä issue."

    both.parakeet = slow_spare
    both.parakeet_run_lock = Watched()
    both.args.beam, both.args.prompt = 1, ""

    def written(speech, **_):
        text = " Njóti, þetta." if len(speech) > 1 else " Hei."
        segment = SimpleNamespace(
            text=text, no_speech_prob=0.0, avg_logprob=-0.1, temperature=0.0
        )
        return [segment], None

    both.whisper = SimpleNamespace(transcribe=written, hf_tokenizer=None, wrote=0)
    spare_heard = []
    with (
        mock.patch.object(module, "read_wav", lambda data: data),
        mock.patch.object(module, "speech_only", lambda samples: samples),
        mock.patch.object(module, "SHORT_SPEECH_S", 0.0),
    ):
        def drifted_phrase():
            spare_heard.append(both.recognize([1, 2], "", "fi")["engine"])

        phrases = [threading.Thread(target=drifted_phrase) for _ in range(2)]
        for phrase in phrases:
            phrase.start()
        assert hearing.wait(THREAD_WAIT_S)
        quick = {}
        other = threading.Thread(target=lambda: quick.update(both.recognize([1], "", "fi")))
        other.start()
        other.join(THREAD_WAIT_S)
        assert quick.get("text") == "Hei." and spare_heard == []
        assert both.parakeet_run_lock.contended.wait(THREAD_WAIT_S)
        finish.set()
        for phrase in phrases:
            phrase.join(THREAD_WAIT_S)
    assert spare_heard == ["parakeet", "parakeet"] and most == [1, 1]
    # Parakeet kept warm while voice mode is in use (#4874): a run on quiet once it
    # has sat KEEP_WARM_EVERY_S, none before voice mode asks anything (a service
    # started at login), none once voice mode has been quiet KEEP_WARM_SPELL_S, and
    # none while a phrase holds the run lock.
    idle = module.Speech(args)
    runs = []
    idle.parakeet = lambda speech: runs.append(len(speech)) or ""
    every, spell = module.KEEP_WARM_EVERY_S, module.KEEP_WARM_SPELL_S
    assert not idle.keep_warm() and runs == []  # never asked: no spell
    idle.voice_request()
    assert idle.keep_warm() and runs == [module.SAMPLE_RATE]
    idle.parakeet_ran_at -= every - 5
    assert not idle.keep_warm() and len(runs) == 1  # warm enough
    idle.parakeet_ran_at -= 5
    with idle.parakeet_run_lock:  # a phrase being heard warms it itself
        assert not idle.keep_warm()
    assert idle.keep_warm() and len(runs) == 2
    # A phrase Parakeet heard counts as a run.
    idle.parakeet_ran_at -= every
    with (
        mock.patch.object(module, "read_wav", lambda data: data),
        mock.patch.object(module, "speech_only", lambda samples: samples),
    ):
        assert idle.transcribe_parakeet([1], "", "fi")["engine"] == "parakeet"
    assert not idle.keep_warm() and len(runs) == 3
    # Quiet past the spell: no more runs until voice mode asks again.
    idle.parakeet_ran_at -= every
    idle.voice_at -= spell
    assert not idle.keep_warm() and len(runs) == 3
    assert not idle.keep_warm_now.is_set()
    idle.voice_request(starting=True)
    assert idle.keep_warm_now.is_set() and idle.keep_warm() and len(runs) == 4
    # Not loaded yet: the keep-warm run loads nothing; the warm-up does.
    unloaded = module.Speech(args)
    unloaded.voice_request()
    assert unloaded.parakeet is None and not unloaded.keep_warm() and unloaded.parakeet is None
    # One failing run is logged and the loop goes on to the next tick.
    failing = module.Speech(args)
    failing.voice_request(starting=True)
    failing.parakeet = mock.Mock(side_effect=[RuntimeError("bad"), ""])
    ticks = []

    def tick(timeout):
        ticks.append(timeout)
        if len(ticks) > 2:
            raise SystemExit
        failing.parakeet_ran_at = -module.KEEP_WARM_EVERY_S  # due again
        return True

    failing.keep_warm_now.wait = tick
    with pytest.raises(SystemExit):
        failing.keep_warm_loop()
    assert failing.parakeet.call_count == 2 and ticks[:2] == [module.KEEP_WARM_RETRY_S] * 2
    assert every - 1 < ticks[2] <= every  # after the run that worked: a full wait
    # The loop sleeps until the next run is due: a phrase heard just before a tick
    # moves the next run to 120 s after it, not about 240 s (#4874 helper checks).
    # Outside a spell it ticks every KEEP_WARM_EVERY_S; never faster than the retry.
    sleepy = module.Speech(args)
    assert sleepy.parakeet_ran_at == float("-inf")  # a host up under 120 s still runs
    assert sleepy.keep_warm_wait(5.0) == every  # no spell yet
    sleepy.voice_at, sleepy.parakeet_ran_at = 1000.0, 1000.0
    assert sleepy.keep_warm_wait(1000.0) == every
    assert sleepy.keep_warm_wait(1100.0) == 20.0
    assert sleepy.keep_warm_wait(1118.0) == module.KEEP_WARM_RETRY_S
    assert sleepy.keep_warm_wait(1000.0 + spell) == every  # the spell is over
    assert "threading.Thread(target=server.speech.keep_warm_loop" in (
        Path(__file__).resolve().parents[1] / "scripts/speech_server.py"
    ).read_text()
    # Freed memory handed back (#4885): once after the requests and keep-warm runs
    # since the last time, only when nothing ran for GIVE_BACK_AFTER_S and no
    # request is being answered, however long it runs.
    quiet = SimpleNamespace(
        last_used=100.0, given_back=100.0, in_flight=0, speech=module.Speech(args)
    )
    give_back = module.SpeechServer.give_back_when_quiet
    after = module.GIVE_BACK_AFTER_S
    given = []
    with mock.patch.object(module, "give_back_memory", lambda: given.append(1)):
        assert not give_back(quiet, 500.0)  # nothing since
        quiet.last_used = 200.0
        assert not give_back(quiet, 201.0)  # not quiet yet
        quiet.in_flight = 1  # a long phrase, or one just accepted
        assert not give_back(quiet, 900.0)
        quiet.in_flight = 0
        assert give_back(quiet, 200.0 + after)
        assert not give_back(quiet, 900.0) and given == [1]
        quiet.speech.parakeet_ran_at = 950.0  # a keep-warm run, no request
        assert not give_back(quiet, 951.0) and give_back(quiet, 950.0 + after)
        assert given == [1, 1]
    assert isinstance(module.host_mib(), int)
    module.give_back_memory()  # the real call, on this host's C library
    # Piper's voices keep no ONNX Runtime memory pool (#4885): the pool kept the most
    # a long reply ever needed, and the service grew by it for good.
    sessions = []
    runtime = SimpleNamespace(
        SessionOptions=lambda: SimpleNamespace(enable_cpu_mem_arena=True),
        InferenceSession=lambda path, sess_options, providers: sessions.append(
            (path, sess_options.enable_cpu_mem_arena, providers)
        )
        or "pool-less",
    )
    loaded = SimpleNamespace(session="pooled", config=SimpleNamespace(espeak_voice="en-us"))
    piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=lambda path: loaded))
    with mock.patch.dict(sys.modules, {"onnxruntime": runtime, "piper": piper}):
        assert module.piper_voice("/v/fi.onnx").session == "pool-less"
    assert sessions == [("/v/fi.onnx", False, ["CPUExecutionProvider"])]
    _a_short_finnish_sentence_is_said_after_a_lead_in(module)
    source = (Path(__file__).resolve().parents[1] / "scripts/speech_server.py").read_text()
    assert "PiperVoice.load(str(path))" not in source
    assert "server.give_back_when_quiet(time.monotonic())" in (
        Path(__file__).resolve().parents[1] / "scripts/speech_server.py"
    ).read_text()
    # The owner's decision on #3766: the model stays loaded, from login on.
    unit = (Path(__file__).resolve().parents[1] / "systemd/agentdeck-speech.service").read_text()
    assert "--idle-exit 0" in unit and "WantedBy=default.target" in unit
    assert "Restart=on-failure" in unit
    # The C library keeps two heaps, set before the process starts (#4885).
    assert "Environment=MALLOC_ARENA_MAX=2" in unit
    # So does the wake word detector, warmed at start (#3793).
    root = Path(__file__).resolve().parents[1]
    wake_unit = (root / "systemd/agentdeck-wake.service").read_text()
    assert "--idle-exit 0" in wake_unit and "WantedBy=default.target" in wake_unit
    assert "server.detector.warm()" in (root / "scripts/wake_server.py").read_text()
    # Loaded but swapped out is as slow as not loaded (#4669).
    for text in (unit, wake_unit):
        service = text.partition("\n[Service]\n")[2].partition("\n[Install]\n")[0]
        assert "\nMemorySwapMax=0\n" in service
    # The language changes only on a sure call; a third language keeps the last one.
    choose = server.module.choose_language
    assert choose({"fi": 0.9, "en": 0.05}, "en") == ("fi", pytest.approx(0.947, abs=0.001))
    assert choose({"en": 0.5, "fi": 0.4}, "fi")[0] == "fi"
    assert choose({"ja": 0.97, "en": 0.02, "fi": 0.005}, "fi")[0] == "fi"
    assert choose({"ja": 0.97, "en": 0.02, "fi": 0.005})[0] == "en"
    # A one-word answer the page started a phrase for (3 chunks of 4096 samples at
    # 48 kHz, about 255 ms) is never too short for the VAD to keep.
    assert server.module.VAD_MIN_SPEECH_MS < 3 * 4096 * 1000 // 48000
    # The service's own defaults match the setting's, for a request naming no voice.
    assert server.module.DEFAULT_VOICES == {
        "en": SpeechConfig().voice_en, "fi": SpeechConfig().voice_fi
    }
    # Parakeet runs on the card with --device cuda, so its weights leave host memory
    # (#4885); a card that cannot load or run it leaves it to the CPU.
    module = server.module
    moved, runs, failing = [], [], set()

    class Inputs(dict):
        def to(self, device):
            runs.append(device)
            return self

    class Model:
        def eval(self):
            return self

        def to(self, device):
            if ("load", device) in failing:
                raise RuntimeError("CUDA out of memory")
            moved.append(device)
            self.device = device
            return self

        def generate(self, **inputs):
            if ("run", self.device) in failing:
                raise RuntimeError("CUDA error: an illegal memory access")
            return SimpleNamespace(sequences=[self.device])

    class Processor:
        def __call__(self, clips, sampling_rate, return_tensors):
            return Inputs()

        def batch_decode(self, found, skip_special_tokens):
            return [f" heard on {found[0]} "]

    def empty_cache():
        if ("free", "cuda") in failing:
            raise RuntimeError("CUDA error: an illegal memory access")

    fakes = {
        "numpy": SimpleNamespace(
            float32="float32",
            zeros=lambda n, kind: [0.0] * n,
            asarray=lambda samples, kind: list(samples),
            concatenate=lambda parts: [x for part in parts for x in part],
        ),
        "torch": SimpleNamespace(
            set_num_threads=lambda n: None,
            inference_mode=contextlib.nullcontext,
            cuda=SimpleNamespace(is_available=lambda: True, empty_cache=empty_cache),
        ),
        "transformers": SimpleNamespace(
            AutoProcessor=SimpleNamespace(from_pretrained=lambda folder: Processor()),
            ParakeetForTDT=SimpleNamespace(from_pretrained=lambda folder: Model()),
        ),
    }

    args = SimpleNamespace(parakeet_model="/m/orukeet", device="cuda")
    with mock.patch.dict(sys.modules, fakes):
        card = module.Speech.__new__(module.Speech)
        card.args, card.parakeet_device = args, ""
        hear = card.load_parakeet()
        assert (hear([0.0]), card.parakeet_device, moved, runs) == (
            "heard on cuda", "cuda", ["cuda"], ["cuda"]
        )
        failing.add(("run", "cuda"))  # the card breaks: this phrase and the rest on the CPU
        assert hear([0.0]) == "heard on cpu" and hear([0.0]) == "heard on cpu"
        assert (card.parakeet_device, moved) == ("cpu", ["cuda", "cpu"])
        moved.clear()
        failing |= {("load", "cuda"), ("free", "cuda")}  # no room, and a card in error
        assert card.load_parakeet()([0.0]) == "heard on cpu" and moved == ["cpu"]
        moved.clear()
        args.device = "cpu"  # no card asked for
        assert card.load_parakeet()([0.0]) == "heard on cpu" and moved == ["cpu"]
    card.whisper_failed, card.args = "no card", SimpleNamespace(
        engine="whisper", parakeet_model="/m/orukeet", model="m", device="cuda", idle_exit=0
    )
    card.parakeet, card.whisper, card.voices = None, None, {}
    card.parakeet_device = ""  # before Parakeet loads: the device it is meant for
    assert card.status()["device"] == "cuda" and card.status()["parakeet_device"] == ""
    card.parakeet_device = "cpu"
    assert card.status()["device"] == "cpu" and card.status()["parakeet_device"] == "cpu"
    # The setup takes the card build of torch where an NVIDIA card answers.
    setup = (Path(__file__).resolve().parents[1] / "scripts/speech_setup.sh").read_text()
    assert "TORCH_BUILD=cu126" in setup and '"torch==2.8.0+$TORCH_BUILD"' in setup


@shipped("scripts/speech_server.py", "scripts/owner_voice_enroll.py")
def test_speech_not_the_owners_is_silenced_before_either_engine_hears_it(tmp_path):
    """The owner check (#5126): a long stretch whose voice is not the owner's, or a
    short one far quieter than the owner on a close mic, or short ones that joined
    are not the owner's (#5129), is silenced before Whisper,
    Parakeet or Parakeet as Whisper's fallback hears the phrase; a check that cannot
    run hears every voice; a new voiceprint is a new snapshot, never a change to one
    in use; and the enrolment script writes one from the owner's close-mic phrases.
    A named microphone's own voice of the owner keeps the owner's quiet speech on a
    laptop's built-in mic (#5130)."""
    import importlib.util
    import sys
    import types
    import wave
    from unittest import mock

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    if "speech_server" not in sys.modules:
        spec = importlib.util.spec_from_file_location("speech_server", scripts / "speech_server.py")
        sys.modules["speech_server"] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules["speech_server"])
    module = sys.modules["speech_server"]
    rate = module.SAMPLE_RATE
    print_file = tmp_path / "owner-voice.json"
    headset = "Bluetooth headset · call"
    laptop = "MacBook Air Microphone (Built-in)"
    print_file.write_text(json.dumps({
        "vector": [3.0, 0.0], "levels": {headset: -13.0},
        "mics": {laptop: [0.0, 2.0], "Webcam": [0.0, 0.0], "Old": [1.0], "Bad": "xy",
                 "Map": {"1": 0, "2": 1}, "Huge": [10**400, 1], "Flag": [True, 0]},
    }))
    # A stretch's samples carry who said it: 0.5 is the owner at -6 dB, 0.1 someone
    # else at -20 dB, 0.01 someone far away at -40 dB.
    owner_vector, other_vector = [1.0, 0.0], [0.1, 0.99]

    def embed(part):
        return owner_vector if part[0] == 0.5 else other_vector

    owner_long = [0.5] * (2 * rate)
    other_long = [0.1] * (2 * rate)
    far_short = [0.01] * (rate // 2)
    loud_short = [0.1] * (rate // 2)
    samples = owner_long + other_long + far_short + loud_short
    spans, start = [], 0
    for part in (owner_long, other_long, far_short, loud_short):
        spans.append({"start": start, "end": start + len(part)})
        start += len(part)
    voice = module.read_voiceprint(print_file)
    assert voice.vector == (1.0, 0.0) and voice.mics == {laptop: (0.0, 1.0)}
    # A ``mics`` that is not a mapping is ignored, never the whole voiceprint.
    odd = tmp_path / "odd.json"
    odd.write_text(json.dumps({"vector": [3.0, 0.0], "mics": ["x"], "levels": "x"}))
    assert module.read_voiceprint(odd).mics == {} and module.read_voiceprint(odd).levels == {}
    odd.write_text('{"vector": [1e400, 0], "levels": {"a": 1e400}}')
    with pytest.raises(ValueError):
        module.read_voiceprint(odd)
    dropped = module.others_spans(samples, spans, headset, voice, embed)
    assert dropped == [
        {**spans[1], "level_db": -20.0, "score": 0.1},
        {**spans[2], "level_db": -40.0, "score": None},
    ]
    # Short stretches are kept on a mic not at the mouth, or one whose level is unknown.
    assert module.others_spans(samples, spans, "Default", voice, embed) == dropped[:1]
    assert module.others_spans(samples, spans, "AirPods · call", voice, embed) == dropped[:1]
    # The default mic standing in for a headset the browser could not open is not at
    # the mouth, even under a baseline an older voiceprint learnt for that label.
    fallback = "Default · call · not the headset asked for"
    stale = module.Voiceprint(voice.vector, {fallback: -13.0, headset: -13.0}, 0.0)
    assert module.others_spans(samples, spans, fallback, stale, embed) == dropped[:1]
    assert module.others_spans(samples, spans, headset, stale, embed) == dropped
    # The owner's quiet speech on the laptop's mic scores low against the owner's
    # voice, high against the owner's as that mic hears it; someone else stays low.
    voices = {0.5: (1.0, 0.0, 0.0), 0.2: (0.1, 0.995, 0.0), 0.1: (0.1, 0.0, 0.995)}
    room = module.Voiceprint((1.0, 0.0, 0.0), {}, 0.0, {laptop: (0.0, 1.0, 0.0)})
    owner_far = [0.2] * (2 * rate)
    heard_far = owner_long + owner_far + other_long
    far_spans = [{"start": i * 2 * rate, "end": (i + 1) * 2 * rate} for i in range(3)]
    far = module.others_spans(heard_far, far_spans, laptop, room, lambda p: voices[p[0]])
    assert far == [{**far_spans[2], "level_db": -20.0, "score": 0.1}]
    other_mic = module.others_spans(heard_far, far_spans, "Default", room, lambda p: voices[p[0]])
    assert [span["score"] for span in other_mic] == [0.1, 0.1]
    # Short bits of a television (#5129), each kept on its own, are judged once more
    # joined when they hold a second of speech; under a second, or the owner's own
    # short bits, they stay.
    bits = [{"start": n * rate // 2, "end": (n + 1) * rate // 2} for n in range(3)]
    tv = [0.1] * (3 * rate // 2)
    assert module.others_spans(tv, bits, "Default", voice, embed) == [
        {**bit, "level_db": -20.0, "score": 0.1} for bit in bits
    ]
    assert module.others_spans(tv, bits[:1], "Default", voice, embed) == []
    assert module.others_spans([0.5] * len(tv), bits, "Default", voice, embed) == []
    # A phrase with a long stretch of the owner's keeps its short ones, and the long
    # one its own verdict.
    mixed = tv + [0.5] * (2 * rate)
    mixed_spans = bits + [{"start": len(tv), "end": len(mixed)}]
    assert module.others_spans(mixed, mixed_spans, "Default", voice, embed) == []
    # A span reaching past the audio counts only the audio it holds.
    past_end = [bits[0], {"start": rate // 2, "end": rate}]
    assert module.others_spans(tv[: rate // 2], past_end, "Default", voice, embed) == []
    # Joined, the owner's short bits on the laptop are judged against its own voice too.
    far_bits = [0.2] * (3 * rate // 2)
    assert module.others_spans(far_bits, bits, laptop, room, lambda p: voices[p[0]]) == []
    assert len(module.others_spans(far_bits, bits, "Default", room, lambda p: voices[p[0]])) == 3
    quiet = module.silenced(samples, dropped)
    assert quiet[: 2 * rate] == owner_long
    assert set(quiet[2 * rate :][: 2 * rate + rate // 2]) == {0.0}
    assert quiet[-1] == 0.1 and len(quiet) == len(samples) and samples[2 * rate] == 0.1

    args = type("A", (), {"engine": "parakeet", "owner_voice": str(print_file),
                          "voice_model": str(tmp_path / "none.onnx")})
    host = module.Speech(args)
    host.owner_voice.session = object()  # the model, loaded
    host.owner_voice.embed = embed
    heard_audio = []

    def parakeet_hears(data, previous="", only=""):
        heard_audio.append(data)
        return {"text": "kerro tilanne", "language": "fi", "engine": "parakeet"}

    host.transcribe_parakeet = parakeet_hears
    with (
        mock.patch.object(module, "read_wav", lambda data: list(data)),
        mock.patch.object(module, "speech_spans", lambda _: spans),
        mock.patch.object(module, "wav_bytes", tuple),
    ):
        heard = host.transcribe(samples, "fi", owner=True, mic=headset)
        assert heard_audio[-1] == tuple(quiet)
        assert heard["dropped_voice"] == [
            {"start": 2.0, "end": 4.0, "level_db": -20.0, "score": 0.1},
            {"start": 4.0, "end": 4.5, "level_db": -40.0, "score": None},
        ]
        # Without the check, or a kiosk's phrase, the audio is heard as it came.
        assert "dropped_voice" not in host.transcribe(samples, "fi", mic=headset)
        assert heard_audio[-1] == samples
        # Whisper's own failure and its foreign-letter fallback hear the filtered audio.
        host.args.engine = "whisper"

        def whisper_fails(*_):
            raise RuntimeError("CUDA failed")

        host.transcribe_whisper = whisper_fails
        host.transcribe(samples, "fi", owner=True, mic=headset)
        assert heard_audio[-1] == tuple(quiet)
        host.transcribe_whisper = lambda data, *_: heard_audio.append(data) or {
            "text": "Þetta", "language": "fi", "speech_s": 4.5}
        host.transcribe(samples, "fi", "fi", owner=True, mic=headset)
        assert heard_audio[-2:] == [tuple(quiet)] * 2
        host.args.engine = "parakeet"
        # A check that fails hears every voice, and says nothing was dropped.

        def broken(part):
            raise RuntimeError("bad fbank")

        host.owner_voice.embed = broken
        assert "dropped_voice" not in host.transcribe(samples, "fi", owner=True, mic=headset)
        assert heard_audio[-1] == samples
        host.owner_voice.embed = embed
        # No voiceprint, or no model: every voice is heard.
        missing = module.OwnerVoice(str(tmp_path / "none.json"), str(tmp_path / "none.onnx"))
        assert missing.snapshot() is None and missing.others(samples, spans, headset) is None
        unloaded = module.OwnerVoice(str(print_file), str(tmp_path / "none.onnx"))
        with mock.patch.dict(sys.modules, {"onnxruntime": None}):
            assert unloaded.others(samples, spans, headset) is None
        assert unloaded.model_failed and unloaded.loaded() is None
        # It is tried again later, so a model downloaded after the start is used.
        unloaded.retry_at = 0.0
        fake_onnx = types.SimpleNamespace(
            SessionOptions=types.SimpleNamespace, InferenceSession=lambda *a, **k: "session"
        )
        with mock.patch.dict(sys.modules, {"onnxruntime": fake_onnx}):
            assert unloaded.loaded() == "session"
    # A new voiceprint is a new snapshot; the one a request holds is unchanged.
    first = host.owner_voice.snapshot()
    assert host.owner_voice.snapshot() is first
    print_file.write_text(json.dumps({"vector": [0.0, 2.0], "levels": {}}))
    os.utime(print_file, (first.mtime + 5, first.mtime + 5))
    second = host.owner_voice.snapshot()
    assert second is not first and second.vector == (0.0, 1.0) and first.vector == (1.0, 0.0)
    # One that cannot be read keeps the last.
    print_file.write_text("{")
    os.utime(print_file, (first.mtime + 9, first.mtime + 9))
    assert host.owner_voice.snapshot() is second

    # The enrolment: close-mic phrases only, at the owner's usual level, and the
    # stretches that agree on one voice.
    enroll_path = scripts / "owner_voice_enroll.py"
    spec = importlib.util.spec_from_file_location("owner_voice_enroll", enroll_path)
    enroll = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(enroll)
    kept = tmp_path / "kept"
    kept.mkdir()
    rows = [{"id": "a", "text": "kerro tilanne", "mic": headset},
            {"id": "b", "text": "joo", "mic": "Default"},
            {"id": "c", "text": "", "mic": headset},
            {"id": "d", "text": "hei", "mic": "unnamed → " + headset},
            {"id": "e", "text": "hei", "mic": "Default · call · not the headset asked for"},
            {"id": "f", "text": "hei", "mic": laptop},
            {"id": "g", "text": "hei", "mic": "unnamed"},
            {"id": "h", "text": "hei", "mic": "Oletus"}]
    (kept / "kept.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    assert [r["id"] for r in enroll.kept_rows(kept)] == ["a", "f"]
    # The kept folder is the deck config's ``[speech] keep_audio_dir``, unless given.
    config = tmp_path / "config.toml"
    assert enroll.kept_dir(str(config)) == enroll.KEPT_DIR
    config.write_text(f'[speech]\nkeep_audio_dir = "{kept}"\n')
    assert enroll.kept_dir(str(config)) == str(kept)
    config.write_text("[speech\n")
    assert enroll.kept_dir(str(config)) == enroll.KEPT_DIR
    config.write_text(f'[speech]\nkeep_audio_dir = "{kept}"\n')
    out = ["--out", str(tmp_path / "unused.json")]
    with (
        mock.patch.object(enroll.speech.OwnerVoice, "loaded", return_value="session"),
        mock.patch.object(enroll, "stretches", side_effect=SystemExit("read")) as read,
    ):
        for given in ([], ["--kept", str(tmp_path / "other")]):
            with pytest.raises(SystemExit):
                enroll.main(["--config", str(config), *out, *given])
        # Without --config, the deck's AGENTDECK_CONFIG names the config.
        with mock.patch.dict(os.environ, {"AGENTDECK_CONFIG": str(config)}):
            with pytest.raises(SystemExit):
                enroll.main(out)
            with pytest.raises(SystemExit):
                enroll.main(["--config", str(tmp_path / "none.toml"), *out])
    assert [c.args[0] for c in read.call_args_list] == [
        kept, tmp_path / "other", kept, Path(enroll.KEPT_DIR).expanduser()
    ]
    (kept / "a.wav").write_bytes(b"not a wav")
    with mock.patch.object(enroll.speech, "read_wav", side_effect=wave.Error("bad header")):
        assert enroll.stretches(kept, enroll.kept_rows(kept)) == []
    found = [(headset, -13.0, owner_long)] * 12 + [(headset, -13.5, other_long)] * 2
    found += [(headset, -30.0, other_long)] * 3
    # The laptop's own voice of the owner: its stretches that agree with the owner's.
    # A generic label gets none, nor a mic with too few.
    found += [(laptop, -36.0, owner_long)] * 10 + [(laptop, -36.0, other_long)] * 3
    found += [("Default", -30.0, owner_long)] * 12 + [("Webcam", -30.0, owner_long)] * 9
    made = enroll.voiceprint(found, embed)
    assert made["vector"] == [1.0, 0.0] and made["stretches"] == 12
    assert made["levels"] == {headset: -13.0}
    assert made["mics"] == {headset: [1.0, 0.0], laptop: [1.0, 0.0]}
    assert made["too_few"] == {"Webcam": 9}
    # A named mic with no long stretch at all is reported too.
    rows = [{"mic": "USB mic"}, {"mic": "Default"}, {"mic": laptop}, {"mic": "Webcam"}]
    assert enroll.with_unheard_mics(made, rows)["too_few"] == {"Webcam": 9, "USB mic": 0}
    with pytest.raises(SystemExit):
        enroll.voiceprint(found[:5], embed)
    # A refresh after many newer headset stretches keeps the older AirPods' level.
    airpods = "AirPods · call"
    busy = [(airpods, -10.0, owner_long)] * 5 + [(headset, -13.0, owner_long)] * 25
    with mock.patch.object(enroll, "MOST_SPANS", 20):
        refreshed = enroll.voiceprint(busy, embed)
    assert refreshed["levels"] == {airpods: -10.0, headset: -13.0}
    assert refreshed["stretches"] == 25 and list(refreshed["mics"]) == [headset]
    out = tmp_path / "print" / "owner-voice.json"
    enroll.write(out, made)
    assert json.loads(out.read_text()) == made and len(list(out.parent.iterdir())) == 1


@pytest.mark.browser
async def test_speech_adds_to_the_draft_never_sends_and_stops_on_send(tmp_path):
    """The button adds no height and a crowded phone row still fits, words land after
    the draft as they are heard, typing mid-dictation moves the anchor, a send aborts
    listening so nothing refills the cleared box, an error says why, Android's growing
    repeats are not doubled, and the language is Finnish until switched."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    from agentdeck import meta_chat
    from agentdeck.models import IssueRef

    app = with_box(_web_app(tmp_path, max_message_chars=500), "codex:test:sid")
    # A chat with an issue has no button for it in the row since #6840.
    app.state.app_state.set_issues("codex:test:sid", [IssueRef("eerovil/agentdeck", 2456)])
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 320, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        sent = []

        page.on("request", lambda r: sent.append(r.post_data or "")
                if r.url.endswith("/messages") else None)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.chat-writer [data-speech-button]")
        await mic.wait_for(state="visible")

        layout = await page.evaluate(
            """() => {
              const form = document.querySelector('form.chat-writer');
              const control = form.querySelector('.speech-control');
              const withMic = form.getBoundingClientRect().height;
              control.style.display = 'none';
              const without = form.getBoundingClientRect().height;
              control.style.display = '';
              const send = form.querySelector('.chat-send');
              const box = control.getBoundingClientRect();
              const picker = form.querySelector('.image-picker').getBoundingClientRect();
              const chips = [...form.querySelectorAll(
                '.composer-actions > .speech-control, .composer-actions > details')]
                .map(el => el.getBoundingClientRect());
              const edge = form.getBoundingClientRect().right;
              return {
                pickerSize: [Math.round(picker.width), Math.round(picker.height)],
                // ＋ sits inside the message box, above the 🎤 row (#4313).
                pickerClear: picker.bottom <= box.top,
                // 🎤 and ⚡; 🎧 needs the speech service (#3470).
                chipsWhole: chips.length === 2 && chips.every(c => c.width >= 29
                  && c.right <= edge),
                addedHeight: Math.round(withMic - without),
                micSize: [Math.round(box.width), Math.round(box.height)],
                sendOnScreen: send.getBoundingClientRect().right <= window.innerWidth,
                overflow: document.documentElement.scrollWidth >
                  document.documentElement.clientWidth,
              };
            }"""
        )

        box = page.locator("#inject-message")
        await box.fill("Fix the")
        await page.evaluate(
            """() => { window.__inputs = 0; document.getElementById('inject-message')
                 .addEventListener('input', () => window.__inputs++); }"""
        )
        await mic.click()
        started = await page.evaluate(
            """() => ({ lang: __speech.last().lang, calls: __speech.last().calls,
                       continuous: __speech.last().continuous,
                       interim: __speech.last().interimResults,
                       pressed: document.querySelector('form.chat-writer [data-speech-button]')
                         .getAttribute('aria-pressed'),
                       status: document.querySelector('form.chat-writer .speech-status')
                         .textContent,
                       focused: document.activeElement.id })"""
        )
        await page.evaluate("__speech.emit([['login bug', false]])")
        interim = await box.input_value()
        await page.evaluate("__speech.emit([['login bug', true], [' today', false]])")
        heard = await box.input_value()
        inputs = await page.evaluate("window.__inputs")

        # The person types mid-dictation: the next words go after what they typed.
        await box.press("End")
        await box.type(", please")
        await page.evaluate(
            "__speech.emit([['login bug', true], [' today', true], [' and add a test', true]])"
        )
        after_typing = await box.input_value()

        # Their own tap keeps the last phrase (stop, not abort).
        await mic.click()
        stopped = await page.evaluate(
            """() => ({ calls: __speech.last().calls,
                       pressed: document.querySelector('form.chat-writer [data-speech-button]')
                         .getAttribute('aria-pressed') })"""
        )

        # A send while listening aborts, and a late result cannot refill the box.
        await mic.click()
        await page.evaluate("__speech.emit([[' now', false]])")
        async with page.expect_response("**/messages"):
            await box.press("Enter")
        await wait_until(page, "the composer cleared after the send",
                         "() => document.getElementById('inject-message').value === ''")
        send_calls = await page.evaluate("__speech.last().calls")
        await page.evaluate("__speech.last().onresult && __speech.emit([[' late', true]])")
        after_send = await box.input_value()

        # An error says why, above the button, without adding a row.
        await mic.click()
        await page.evaluate("__speech.fail('not-allowed'); __speech.last().onend()")
        error = await page.evaluate(
            """() => { const s = document.querySelector('form.chat-writer .speech-status');
                       const b = document.querySelector('form.chat-writer [data-speech-button]');
                       return { text: s.textContent, shown: !s.hidden,
                                pressed: b.getAttribute('aria-pressed') }; }"""
        )

        # Chrome on Android re-reports the growing sentence; it lands once.
        await box.fill("")
        await mic.click()
        await page.evaluate(
            """__speech.emit([['okay', true], ['okay it', true], ['Okay it works', true],
                             ['but', true], ['but I', true], ['but I cannot', false]])"""
        )
        android = await box.input_value()

        # Tapping the bubble switches to English, keeping what was heard, and listens on.
        await page.locator("form.chat-writer [data-speech-lang-cycle]").click()
        switched = await page.evaluate(
            """() => ({ recognizers: __speech.made.length, previous: __speech.made.at(-2).calls,
                       lang: __speech.last().lang, calls: __speech.last().calls,
                       pressed: document.querySelector('form.chat-writer [data-speech-button]')
                         .getAttribute('aria-pressed'),
                       status: document.querySelector('form.chat-writer .speech-status')
                         .textContent })"""
        )
        await page.evaluate("__speech.emit([['change the language', true]])")
        after_switch = await box.input_value()
        await mic.click()

        # The language chosen on /settings is the one the recognizer is asked for.
        await page.goto(f"{base_url}/settings")
        switched_setting = await page.input_value("[data-speech-lang-setting]")
        await page.select_option("[data-speech-lang-setting]", "fi-FI")
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await mic.click()
        chosen = await page.evaluate("__speech.last().lang")
        await page.goto(f"{base_url}/settings")
        remembered = await page.input_value("[data-speech-lang-setting]")

        # A browser with no speech recognition shows no button at all.
        bare = await browser.new_context(viewport={"width": 360, "height": 780},
                                         service_workers="block")
        await bare.add_init_script(_NO_RECOGNITION)
        bare_page = await bare.new_page()
        await bare_page.goto(f"{base_url}/sessions/codex:test:sid")
        await bare_page.wait_for_selector("form.chat-writer #inject-message")
        bare_visible = await bare_page.locator(
            "form.chat-writer [data-speech-button]").is_visible()

        # In the deck chat 🎧 joins the row, and the crowded row still fits.
        app.state.db.record_deck_chat_start("first", meta_chat.FIRST)
        tie(app.state.app_state.budget_db, "first", "codex:test:sid")
        app.state.templates.env.globals["host_speech"] = True
        hosted = await browser.new_context(viewport={"width": 320, "height": 780},
                                           service_workers="block")
        await hosted.add_init_script(_NO_RECOGNITION)
        await hosted.add_init_script(_FAKE_MICROPHONE)
        hosted_page = await hosted.new_page()
        await hosted_page.goto(f"{base_url}/sessions/codex:test:sid")
        await hosted_page.locator("form.chat-writer [data-voice-start]").wait_for(
            state="visible")
        crowded = await hosted_page.evaluate(
            """() => {
              const form = document.querySelector('form.chat-writer');
              const edge = form.getBoundingClientRect().right;
              const chips = [...form.querySelectorAll(
                '.composer-actions > .speech-control, .composer-actions > details')]
                .map(el => el.getBoundingClientRect());
              const send = form.querySelector('.chat-send');
              return {
                chips: chips.filter(c => c.width >= 29 && c.right <= edge).length,
                sendOnScreen: send.getBoundingClientRect().right <= window.innerWidth,
                overflow: document.documentElement.scrollWidth >
                  document.documentElement.clientWidth,
              };
            }"""
        )
        # The microphone's border says what the talk is doing, with the marks
        # voice.js sets: idle none, on, then waiting for its name (#6121).
        borders = await hosted_page.evaluate("""() => {
            const mic = document.querySelector('.chat-writer [data-voice-mic]');
            mic.style.transition = 'none';
            const seen = [getComputedStyle(mic).borderColor];
            mic.setAttribute('data-voice-hears', '');
            seen.push(getComputedStyle(mic).borderColor);
            mic.setAttribute('data-voice-state', 'waiting');
            seen.push(getComputedStyle(mic).borderColor);
            return seen;
        }""")
        assert borders[0] == "rgba(0, 0, 0, 0)" and len(set(borders)) == 3, borders
        await browser.close()

    assert layout == {"pickerSize": [34, 34], "pickerClear": True, "chipsWhole": True,
                      "addedHeight": 0, "micSize": [30, 34], "sendOnScreen": True,
                      "overflow": False}
    assert started == {"lang": "fi-FI", "calls": ["start"], "continuous": True,
                       "interim": True, "pressed": "true", "status": "Listening · Suomi",
                       "focused": "inject-message"}
    assert interim == "Fix the login bug"
    # Another result in the same run is not a pause, so no full stop (#2469).
    assert heard == "Fix the login bug today"
    assert inputs == 2
    assert after_typing == "Fix the login bug today, please and add a test"
    assert stopped == {"calls": ["start", "stop"], "pressed": "false"}
    assert len(sent) == 1 and "Fix the login bug today, please and add a test. Now" in sent[0]
    assert send_calls == ["start", "abort"]
    assert after_send == ""
    assert error == {"text": "Microphone blocked", "shown": True, "pressed": "false"}
    assert android == "Okay it works but I cannot"
    assert switched == {"recognizers": 5, "previous": ["start", "stop"], "lang": "en-US",
                        "calls": ["start"], "pressed": "true", "status": "Listening · English"}
    assert after_switch == "Okay it works but I cannot. Change the language"
    assert switched_setting == "en-US"
    assert chosen == "fi-FI"
    assert remembered == "fi-FI"
    assert bare_visible is False
    assert crowded == {"chips": 3, "sendOnScreen": True, "overflow": False}


def test_both_new_work_forms_offer_dictation(tmp_path, monkeypatch):
    """#2464: the front page's New work and a chat's "New work from this chat"."""
    from test_new_work import IssueRef, _app, _client

    app, _gh = _app(tmp_path, monkeypatch)
    key = "claude_code:test:sid1"
    app.state.app_state.add_issue(key, IssueRef("eerovil/agentdeck", 2400))
    client = _client(app)
    front = client.get("/").text
    chat = client.get(f"/sessions/{key}").text

    for page, box_id in ((front, "new-work"), (chat, "new-work"), (chat, "session-new-work")):
        box = page.split(f'id="{box_id}"', 1)[1]
        actions = box.split('class="composer-actions"', 1)[1].split("</form>", 1)[0]
        assert "data-speech-button" in actions


@pytest.mark.browser
async def test_speech_fills_the_new_work_form_and_stops_when_it_is_filed(
    tmp_path, monkeypatch
):
    """On the front page, the New work 🎤 writes into New work's text, adds no row,
    and filing aborts listening so nothing refills the cleared box."""
    from conftest import async_playwright, wait_until
    from test_new_work import _app, _creates
    from test_web import _live_server

    app, gh = _app(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block",
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.goto(f"{base_url}/")
        box = page.locator("dialog#new-work")
        await page.locator("[data-new-work-open]").first.click()
        form = box.locator("form")
        mic = form.locator("[data-speech-button]")
        await mic.wait_for(state="visible")

        layout = await form.evaluate(
            """form => {
              const actions = form.querySelector('.composer-actions');
              const control = actions.querySelector('.speech-control');
              const withMic = actions.getBoundingClientRect().height;
              control.style.display = 'none';
              const without = actions.getBoundingClientRect().height;
              control.style.display = '';
              const file = actions.querySelector('button[type=submit]').getBoundingClientRect();
              return {
                addedHeight: Math.round(withMic - without),
                fileOnScreen: file.right <= window.innerWidth,
                overflow: document.documentElement.scrollWidth >
                  document.documentElement.clientWidth,
              };
            }"""
        )

        message = form.locator('textarea[name="message"]')
        await message.fill("Usage chart")
        await mic.click()
        await page.evaluate("__speech.emit([['labels overlap on phone', true]])")
        heard = await message.input_value()

        await page.evaluate("__speech.emit([['labels overlap on phone', true], [' now', false]])")
        await form.locator('button[type="submit"]').click()
        await box.locator('[data-new-work-receipt="sent"]').wait_for()
        await wait_until(page, "the New work form cleared after filing",
                         """() => document.querySelector(
                              '#new-work textarea[name=message]').value === ''""")
        calls = await page.evaluate("__speech.last().calls")
        await page.evaluate("__speech.emit([[' late', true]])")
        after = await message.input_value()
        await browser.close()

    assert layout == {"addedHeight": 0, "fileOnScreen": True, "overflow": False}
    assert heard == "Usage chart labels overlap on phone"
    assert calls == ["start", "abort"]
    assert after == ""
    ((_argv, stdin, _repo),) = _creates(gh)
    assert json.loads(stdin)["body"].startswith("Usage chart labels overlap on phone now")


@pytest.mark.browser
async def test_speech_keeps_listening_when_the_browser_ends_a_phrase(tmp_path):
    """#2464: a browser that ends recognition after a pause or a silence is restarted,
    the next words land after what was heard, and only a recognizer that keeps ending
    at once with nothing heard is given up on, saying so."""
    from conftest import async_playwright
    from test_inject import _live_server, _web_app

    app = with_box(_web_app(tmp_path, max_message_chars=500), "codex:test:sid")
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.chat-writer [data-speech-button]")
        await mic.wait_for(state="visible")
        box = page.locator("#inject-message")
        state = """() => ({
          value: document.getElementById('inject-message').value,
          calls: __speech.last().calls.slice(), made: __speech.made.length,
          pressed: document.querySelector('form.chat-writer [data-speech-button]')
            .getAttribute('aria-pressed'),
          status: document.querySelector('form.chat-writer .speech-status').hidden
            ? '' : document.querySelector('form.chat-writer .speech-status').textContent })"""

        await box.fill("Fix")
        await mic.click()
        await page.evaluate("__speech.emit([['the login bug', true]])")
        # The browser ends after a phrase, then reports silence and ends again.
        await page.evaluate("__speech.last().onend()")
        await page.evaluate("__speech.fail('no-speech'); __speech.last().onend()")
        paused = await page.evaluate(state)
        # A new run numbers its results from zero; they go after what was heard.
        await page.evaluate("__speech.emit([['and add a test', true]])")
        resumed = await page.evaluate(state)

        # Ending at once, again and again, with nothing heard is given up on.
        for _ in range(3):
            await page.evaluate("__speech.last().onend()")
        given_up = await page.evaluate(state)
        await browser.close()

    assert paused == {"value": "Fix the login bug.", "calls": ["start"] * 3, "made": 1,
                      "pressed": "true", "status": "Listening · Suomi"}
    assert resumed["value"] == "Fix the login bug. And add a test"
    assert given_up == {"value": "Fix the login bug. And add a test.",
                        "calls": ["start"] * 5, "made": 1, "pressed": "false",
                        "status": "Dictation stopped"}


@pytest.mark.browser
async def test_speech_lands_a_sentence_once_however_the_browser_re_reports_it(tmp_path):
    """#2464: a final version with punctuation, one that corrects the last word (or,
    #2472, a word mid-sentence), a shorter re-report, and a sentence repeated after a restart
    each land once, while a new phrase that merely starts with the same letters is kept."""
    from conftest import async_playwright
    from test_inject import _live_server, _web_app

    app = with_box(_web_app(tmp_path, max_message_chars=500), "codex:test:sid")
    cases = {
        "punctuation": ("[['okay', true], ['okay it', true], ['Okay, it works.', true]]",
                        "Okay, it works."),
        "corrected": ("[['okay if', true], ['okay it works', true]]", "Okay it works"),
        "shorter": ("[['okay it works', true], ['okay it', true]]", "Okay it works"),
        "prefix-letters": ("[['go', true], ['good morning', true]]", "Go good morning"),
        "desktop": ("[['fix the', true], [' login bug', true]]", "Fix the login bug"),
        # #2472: Chrome on Android re-reported whole sentences with a word
        # corrected in the middle, and each landed twice.
        "corrected-mid": (
            "[['no pituus riippuu siitä että kuin monta kuvaa siellä nyt on', true],"
            " ['no pituus riippuu siitä että kuinka monta kuvaa siellä nyt on ja', true]]",
            "No pituus riippuu siitä että kuinka monta kuvaa siellä nyt on ja"),
        "corrected-same-length": (
            "[['videot kaikkiin videot säilytetään 20 sekuntia', true],"
            " ['videot kaikki videot säilytetään 20 sekuntia', true]]",
            "Videot kaikki videot säilytetään 20 sekuntia"),
        "same-opening": ("[['fix the login bug', true], ['fix the test and docs', true]]",
                         "Fix the login bug fix the test and docs"),
        "short-new": ("[['fix the', true], ['add the tests', true]]",
                      "Fix the add the tests"),
        "near-identical": ("[['i like apples today', true], ['i like oranges today', true]]",
                           "I like apples today i like oranges today"),
    }
    got = {}
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.chat-writer [data-speech-button]")
        await mic.wait_for(state="visible")
        box = page.locator("#inject-message")
        for name, (results, _want) in cases.items():
            await box.fill("")
            await mic.click()
            await page.evaluate(f"__speech.emit({results})")
            got[name] = await box.input_value()
            await mic.click()

        # The browser ends after a sentence and the next run repeats it, grown.
        await box.fill("")
        await mic.click()
        await page.evaluate("__speech.emit([['okay it works', true]])")
        await page.evaluate("__speech.last().onend()")
        await page.evaluate("__speech.emit([['okay it works fine', true], ['thanks', true]])")
        got["after-restart"] = await box.input_value()
        await browser.close()

    want = {name: text for name, (_results, text) in cases.items()}
    # The next run re-reports the sentence grown, so it was not finished yet.
    want["after-restart"] = "Okay it works fine thanks"
    assert got == want


@pytest.mark.browser
async def test_speech_ends_each_phrase_with_a_full_stop(tmp_path):
    """#2469: the browser's own punctuation is asked for where it exists; otherwise a
    phrase the browser paused after gets a full stop and the next a capital, the phrase
    still being heard stays open, a mark the browser added is kept, and dictating into the middle
    of a sentence neither capitalises it nor splits it with a full stop."""
    from conftest import async_playwright
    from test_inject import _live_server, _web_app

    app = with_box(_web_app(tmp_path, max_message_chars=500), "codex:test:sid")
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.chat-writer [data-speech-button]")
        await mic.wait_for(state="visible")
        box = page.locator("#inject-message")
        got = {}

        # The phone's Chrome today: no setting, and no punctuation. The issue's own
        # words, Android-style, the browser ending after every pause.
        await mic.click()
        got["asked"] = await page.evaluate("'unspokenPunctuation' in __speech.last()")
        for phrase in ("moi haluaisin nyt kokeilla tätä", "toimiiko", "ei toimi",
                       "Aa toimii sittenkin joo"):
            await page.evaluate(f"__speech.emit([['{phrase}', true]])")
            got.setdefault("open", await box.input_value())
            await page.evaluate("__speech.last().onend()")
        await page.evaluate("__speech.emit([['älä', true], ['älä lopeta', false]])")
        got["listening"] = await box.input_value()
        await mic.click()
        got["issue"] = await box.input_value()

        # A mark the browser added stays, and a comma leaves the next word small.
        await box.fill("")
        await mic.click()
        for phrase in ("is it done?", "well,"):
            await page.evaluate(f"__speech.emit([['{phrase}', true]])")
            await page.evaluate("__speech.last().onend()")
        await page.evaluate("__speech.emit([['almost', true]])")
        await mic.click()
        got["own-marks"] = await box.input_value()

        # Into the middle of a sentence: no capital, and no full stop before the rest.
        await box.fill("Fix  soon")
        await box.evaluate("el => el.setSelectionRange(4, 4)")
        await mic.click()
        await page.evaluate("__speech.emit([['the login bug', true]])")
        await mic.click()
        got["middle"] = await box.input_value()

        # A browser that has the setting is asked to punctuate.
        await page.evaluate(
            "window.SpeechRecognition.prototype.unspokenPunctuation = false")
        await box.fill("")
        await mic.click()
        got["enabled"] = await page.evaluate(
            "Object.prototype.hasOwnProperty.call(__speech.last(), 'unspokenPunctuation')"
            " && __speech.last().unspokenPunctuation")
        await mic.click()
        await browser.close()

    assert got == {
        "asked": False,
        "open": "Moi haluaisin nyt kokeilla tätä",
        "listening": ("Moi haluaisin nyt kokeilla tätä. Toimiiko. Ei toimi. "
                      "Aa toimii sittenkin joo. Älä lopeta"),
        "issue": ("Moi haluaisin nyt kokeilla tätä. Toimiiko. Ei toimi. "
                  "Aa toimii sittenkin joo. Älä lopeta."),
        "own-marks": "Is it done? Well, almost.",
        "middle": "Fix the login bug soon",
        "enabled": True,
    }


@pytest.mark.browser
async def test_speech_ends_a_phrase_after_a_short_silence_on_desktop(tmp_path):
    """#2480: desktop Chrome keeps listening through a pause, so 0.6 s of silence after
    a final result is the pause. Results arriving back to back stay one sentence, a
    re-guess of a word already heard does not restart the count, new words do, and
    stopping or sending leaves no full stop to land later."""
    from conftest import async_playwright
    from test_inject import _live_server, _web_app

    app = with_box(_web_app(tmp_path, max_message_chars=500), "codex:test:sid")
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.clock.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.chat-writer [data-speech-button]")
        await mic.wait_for(state="visible")
        box = page.locator("#inject-message")
        await page.clock.pause_at(await page.evaluate("Date.now()") + 1000)
        got = {}

        # Desktop Chrome: one run, each phrase reported once, never an `end`.
        await mic.click()
        await page.evaluate("__speech.emit([['fix the', true]])")
        await page.clock.run_for(300)
        await page.evaluate("__speech.emit([['fix the', true], [' login bag', true]])")
        await page.clock.run_for(599)
        got["no-pause-yet"] = await box.input_value()
        # Chrome re-guesses a word it already heard: not speech, so the count goes on.
        await page.evaluate("__speech.emit([['fix the', true], [' login bug', true]])")
        await page.clock.run_for(1)
        got["paused"] = await box.input_value()
        # New words, still being heard, then final: the next sentence.
        await page.evaluate(
            "__speech.emit([['fix the', true], [' login bug', true], [' and add', false]])")
        await page.clock.run_for(700)
        got["still-speaking"] = await box.input_value()
        await page.evaluate(
            "__speech.emit([['fix the', true], [' login bug', true], [' and add a test', true]])")
        await page.clock.run_for(600)
        got["second"] = await box.input_value()
        await mic.click()

        # Sending inside the 0.6 s leaves nothing to fire into the cleared composer.
        await box.fill("")
        await mic.click()
        await page.evaluate("__speech.emit([['ship it', true]])")
        await page.evaluate("document.querySelector('form.chat-writer').requestSubmit()")
        await box.fill("")
        await page.clock.run_for(1000)
        got["after-send"] = await box.input_value()
        await browser.close()

    assert got == {
        "no-pause-yet": "Fix the login bag",
        "paused": "Fix the login bug.",
        "still-speaking": "Fix the login bug. And add",
        "second": "Fix the login bug. And add a test.",
        "after-send": "",
    }


class _HostVoice:
    """The deck's speech service for voice mode, faked at its two routes. `said` is
    every text read aloud, as asked for; `hear(text)` speaks into the fake microphone
    (`_FAKE_MICROPHONE`), and the host transcribes that phrase as `text`. A phrase
    with nothing queued is heard as no words. `hold` reads for 20 s (or that many
    seconds), and `hang`
    never answers a reading, as a browser that will not play in the background.
    `wait`, an event, holds each transcription until it is set. A text holding a
    piece in `held` reads for 20 s alone, so a reading can be stopped in its second
    sentence (#5139)."""

    def __init__(self, page):
        self.page = page
        self.said, self.phrases, self.queue, self.hung = [], [], [], []
        self.bodies = []
        self.hold = self.hang = False
        self.held = set()
        self.wait = None

    async def install(self):
        await self.page.route("**/api/speech/say", self._say)
        await self.page.route("**/api/speech/transcribe*", self._transcribe)

    async def _say(self, route):
        body = json.loads(route.request.post_data)
        self.said.append(body["text"])
        if self.hang:
            self.hung.append(route)
            return
        hold = 20 if self.hold is True else self.hold
        if any(piece in body["text"] for piece in self.held):
            hold = 20
        body = _silent_wav(seconds=hold or 0.2)
        await route.fulfill(status=200, body=body, content_type="audio/wav")

    async def _transcribe(self, route):
        text = self.queue.pop(0) if self.queue else ""
        self.phrases.append(text)
        self.bodies.append(route.request.post_data_buffer)
        if self.wait:
            await self.wait.wait()
        await route.fulfill(status=200, content_type="application/json",
                            body=json.dumps({"text": text, "language": "en"}))

    async def sound(self, ms=400):
        await self.page.evaluate("__mic.level(0.5)")
        await self.page.wait_for_timeout(ms)
        await self.page.evaluate("__mic.level(0)")

    async def hear(self, text, ms=400):
        """Says `text` and returns once the host has been asked for it."""
        self.queue.append(text)
        asked = len(self.phrases)
        await self.sound(ms)
        for _ in range(60):
            if len(self.phrases) > asked:
                return
            await self.page.wait_for_timeout(50)
        raise AssertionError(f"the host was never asked for {text!r}")


async def _voice_page(playwright, base_url, *, phone=True, scripts=(), agent_suffix=""):
    """A page on the test chat with a fake microphone and the fake speech service.
    `agent_suffix` is added to the browser's user agent, as the Android app adds its
    marker (#4860)."""
    browser = await playwright.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
    # A phone: a wide page mounts the front list beside the chat after load, and
    # that navigation turns voice mode off if the tap came first.
    sizes = {"viewport": {"width": 360, "height": 780}} if phone else {}
    if agent_suffix:
        probe = await browser.new_page()
        sizes["user_agent"] = await probe.evaluate("navigator.userAgent") + agent_suffix
        await probe.close()
    context = await browser.new_context(service_workers="block", **sizes)
    await context.add_init_script(_FAKE_MICROPHONE)
    for script in scripts:
        await context.add_init_script(script)
    page = await context.new_page()
    host = _HostVoice(page)
    await host.install()
    return browser, page, host


def _host_voice_app(tmp_path, **kwargs):
    from test_inject import _web_app

    app = with_box(_web_app(tmp_path, **kwargs), "codex:test:sid")
    app.state.templates.env.globals["host_speech"] = True
    return app


async def _until(page, what, check, timeout_ms=6000):
    """Waits for `check()`, a test-side condition such as a route's count, to be true."""
    for _ in range(timeout_ms // 50):
        if check():
            return
        await page.wait_for_timeout(50)
    raise AssertionError(f"never happened: {what}")


_FAKE_MICROPHONE = """
(() => {
  window.__asked = [];
  window.__liveAtOpen = [];
  window.__streams = [];
  window.__devices = [];
  navigator.mediaDevices.enumerateDevices = async () => window.__devices;
  navigator.mediaDevices.getUserMedia = async (constraints) => {
    window.__asked.push(constraints.audio);
    window.__liveAtOpen.push(window.__streams.filter((s) => s.active).length);
    const ctx = new AudioContext();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    gain.gain.value = 0;
    const dest = ctx.createMediaStreamDestination();
    osc.connect(gain).connect(dest);
    osc.start();
    // Road rumble (#4249): a 40 Hz hum beside the 440 Hz "voice", silent until asked.
    const low = ctx.createOscillator();
    low.frequency.value = 40;
    const lowGain = ctx.createGain();
    lowGain.gain.value = 0;
    low.connect(lowGain).connect(dest);
    low.start();
    window.__mic = {
      level(value) { gain.gain.cancelScheduledValues(0); gain.gain.value = value; },
      // The page's own tick heard back (#4364): a 520 Hz sine rising and falling
      // over `ms`, made on first use.
      echo(value, ms) {
        if (!this.tickGain) {
          const tick = ctx.createOscillator();
          this.tickGain = ctx.createGain();
          this.tickGain.gain.value = 0;
          tick.connect(this.tickGain).connect(dest);
          tick.start();
          tick.frequency.value = 520;
        }
        const at = ctx.currentTime;
        const level = this.tickGain.gain;
        level.cancelScheduledValues(0);
        level.setValueAtTime(0, at);
        level.linearRampToValueAtTime(value, at + 0.02);
        level.linearRampToValueAtTime(0, at + ms / 1000);
      },
      // Sound for exactly `ms`, by the audio clock: a level set and unset from the
      // test lasts its round trips longer.
      pulse(value, ms) {
        const at = ctx.currentTime;
        gain.gain.cancelScheduledValues(0);
        gain.gain.setValueAtTime(value, at);
        gain.gain.setValueAtTime(0, at + ms / 1000);
      },
      // Levels one after another, each [value, ms], then silence.
      steps(list) {
        let at = ctx.currentTime;
        gain.gain.cancelScheduledValues(0);
        for (const [value, ms] of list) {
          gain.gain.setValueAtTime(value, at);
          at += ms / 1000;
        }
        gain.gain.setValueAtTime(0, at);
      },
      // Rumble rising and falling between `low` and `high` every 0.34 s for `ms`,
      // in ramps, so no click reaches above the hum.
      rumble(low, high, ms) {
        let at = ctx.currentTime;
        lowGain.gain.cancelScheduledValues(0);
        lowGain.gain.setValueAtTime(low, at);
        for (let n = 1; n * 340 <= ms; n++) {
          lowGain.gain.linearRampToValueAtTime(n % 2 ? high : low, at + n * 0.34);
        }
      },
      stream: dest.stream,
    };
    window.__streams.push(dest.stream);
    return dest.stream;
  };
})();
"""


def _silent_wav(seconds=0.2, rate=16000):
    import io
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"\0\0" * int(seconds * rate))
    return buffer.getvalue()


@pytest.mark.browser
async def test_dictation_listens_through_the_host_and_falls_back_to_the_browser(tmp_path):
    """With a speech service, 🎤 shows even with no browser recognizer (Firefox): each
    phrase cut at a pause goes to the host and lands in the draft unsent, and the
    phrase being spoken when 🎤 is tapped off still lands. A dead service hands
    listening to the browser's recognizer where there is one (#3422)."""
    import asyncio
    import json
    from urllib.parse import quote

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = with_box(_web_app(tmp_path, max_message_chars=1000), "codex:test:sid")
    app.state.templates.env.globals["host_speech"] = True
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        sent, phrases, queries = [], [], []
        heard = ["Fix the login bug.", "and add a test"]
        host = {"up": True}

        async def transcribe(route):
            phrases.append(route.request.post_data_buffer[:4])
            queries.append(route.request.url.partition("?")[2])
            if not host["up"]:
                await route.fulfill(status=503, body="{}", content_type="application/json")
                return
            if host.get("hold"):
                await host["hold"].wait()
            await page.wait_for_timeout(300)
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"text": heard[len(phrases) - 1], "language": "en"}))

        cut = asyncio.Event()

        async def quick(route):
            # The first is held until the next phrase is cut, so the two land together.
            phrases.append(route.request.post_data_buffer[:4])
            if heard[len(phrases) - 1] == "it fails":
                await cut.wait()
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"text": heard[len(phrases) - 1], "language": "en"}))

        async def speak(ms=400):
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(ms)
            await page.evaluate("__mic.level(0)")

        draft = "() => document.querySelector('form.chat-writer textarea').value"
        bubble = "form.chat-writer .speech-control:not(.voice-control) .speech-status"
        context = await browser.new_context(service_workers="block")
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        page = await context.new_page()
        page.on("request", lambda r: sent.append(r.post_data or "")
                if r.url.endswith("/messages") else None)
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.chat-writer [data-speech-button]")
        # Bluetooth earbuds, whose name shows only once the microphone is allowed: it
        # opens plain, then swaps in a stream opened for them (#3842).
        await page.evaluate("""() => { let first = true;
            __devices = [{ kind: 'audioinput', label: 'Bluetooth headset' }];
            navigator.mediaDevices.enumerateDevices = async () => {
              if (first) { first = false; return []; }
              return __devices;
            }; }""")
        await mic.click()
        await wait_until(page, "the microphone is recording", "() => !!window.__mic")
        await wait_until(page, "the earbuds' stream is swapped in", "() => __asked.length === 2")
        status = await page.locator(bubble).text_content()
        # A cold start (#3722): a phrase slow to come back says the service is
        # starting while it loads, and the bubble goes back to listening after.
        host["hold"] = asyncio.Event()
        await page.route("**/api/speech/status", lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"loaded": false}'))
        await speak()
        await wait_until(page, "the bubble says the service is starting",
                         f"() => document.querySelector('{bubble}').textContent"
                         ".startsWith('Starting speech service… ')", timeout=5000)
        host["hold"].set()
        host["hold"] = None
        await wait_until(page, "the first phrase landed",
                         draft + " === 'Fix the login bug.'", timeout=5000)
        listening_again = await page.locator(bubble).text_content()
        # The earbuds leave: a plain stream again, and dictation goes on through it.
        await page.evaluate("""() => { __devices = [];
            navigator.mediaDevices.dispatchEvent(new Event('devicechange')); }""")
        await wait_until(page, "a plain stream again", "() => __asked.length === 3")
        swaps = await page.evaluate("[__asked, __liveAtOpen]")
        # Tapped off mid-phrase: what was being said is still transcribed, and an
        # unpunctuated phrase gets its full stop and capital at once.
        # Two quick phrases, the second landing well inside 0.6 s of the first, each
        # unpunctuated, still end as two sentences.
        heard[1:1] = ["it fails", "on mobile"]
        await page.route("**/api/speech/transcribe*", quick)
        # The pause between them is well past the 0.8 s that cuts a phrase: at 0.9 s
        # a slow machine heard one phrase (#3433).
        await speak()
        await page.wait_for_timeout(1500)
        await speak()
        await page.wait_for_timeout(1500)
        cut.set()
        await wait_until(page, "two quick phrases landed",
                         draft + " === 'Fix the login bug. It fails. On mobile.'", timeout=5000)
        await page.unroute("**/api/speech/transcribe*", quick)
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(400)
        await mic.click()
        pressed = await mic.get_attribute("aria-pressed")
        await wait_until(page, "the last phrase landed after the tap",
                         draft + " === 'Fix the login bug. It fails. On mobile. And add a test.'",
                         timeout=5000)
        tracks = await page.evaluate("() => __mic.stream.getTracks().map((t) => t.readyState)")

        # A dead service says so, and with no browser recognizer the next tap tries
        # the host again rather than doing nothing.
        host["up"] = False
        await mic.click()
        await wait_until(page, "recording again", "() => __mic.stream.active")
        await speak()
        await wait_until(page, "the failure is shown with a Retry",
                         f"() => document.querySelector('{bubble}').textContent"
                         " === 'Speech service unreachable · Retry'", timeout=5000)
        # The next tap tries the host again, sending the phrase it kept first (#3722).
        await mic.click()
        await wait_until(page, "the kept phrase was sent again",
                         "() => document.querySelector('" + bubble + " [data-speech-retry]')",
                         timeout=5000)
        retried = len(phrases)
        # The service is back: Retry lands the lost phrase and listens on.
        heard[:] = heard + [""] * (len(phrases) - len(heard)) + [
            "it was lost", "and this too", "sent too soon"]
        host["up"] = True
        await page.locator(f"{bubble} [data-speech-retry]").click()
        await wait_until(page, "the kept phrase landed",
                         draft + " === 'Fix the login bug. It fails. On mobile. And add a test."
                         " It was lost.'", timeout=5000)
        await speak()
        await wait_until(page, "listening went on",
                         draft + " === 'Fix the login bug. It fails. On mobile. And add a test."
                         " It was lost. And this too.'", timeout=5000)
        recovered = await mic.get_attribute("aria-pressed")
        # A send while a phrase is still being transcribed (a cold start) drops its
        # late words but keeps its audio for a Retry.
        host["hold"] = asyncio.Event()
        await speak()
        for _ in range(50):
            if len(phrases) == 9:
                break
            await page.wait_for_timeout(100)
        async with page.expect_response("**/messages"):
            await page.locator("form.chat-writer textarea").press("Enter")
        kept = await page.locator(bubble).text_content()
        host["hold"].set()
        await page.wait_for_timeout(500)
        after_send = await page.evaluate(draft)
        host["up"] = False
        await context.close()

        # Chrome, with a dead service: the browser's recognizer takes over.
        context = await browser.new_context(service_workers="block")
        await context.add_init_script(_FAKE_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        page = await context.new_page()
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.chat-writer [data-speech-button]").click()
        await wait_until(page, "the microphone is recording", "() => !!window.__mic")
        await speak()
        await wait_until(page, "the browser's recognizer took over",
                         "() => __speech.made.length === 1", timeout=5000)
        fallback = await page.locator(bubble).text_content()
        await page.evaluate("__speech.emit([['add a test', true]])")
        typed = await page.evaluate(draft)
        asked = await page.evaluate("__asked")
        await browser.close()

    # Opened plain, so a phone stays out of call mode, and for earbuds while they are
    # connected (#3842).
    plain = {"echoCancellation": False, "noiseSuppression": False, "autoGainControl": False}
    headset = {"echoCancellation": True, "noiseSuppression": True, "autoGainControl": True}
    assert asked == [plain]
    # Each stream opened with the one before it already let go of.
    assert swaps == [[plain, headset, plain], [0, 0, 0]]

    assert status == "Listening"
    assert listening_again == "Listening"
    assert pressed == "false"
    assert tracks == ["ended"]
    assert phrases[:4] == [b"RIFF"] * 4 and len(phrases) == 10
    # Each phrase names the microphone that heard it, the earbuds in call mode (#4249).
    assert queries[0] == "source=dictation&mic=" + quote("MediaStreamAudioDestinationNode · call")
    assert retried == 6
    assert recovered == "true"
    assert len(sent) == 1 and "It was lost. And this too." in sent[0]
    assert kept == "Not transcribed · Retry"
    assert after_send == ""
    assert fallback == "Host unreachable · Suomi · Retry"
    assert typed == "Add a test"


@pytest.mark.browser
async def test_the_deck_chat_loads_and_listens_with_the_browsers_own_speech_api(tmp_path):
    """No fakes: Chromium's own speech objects. Asking for on-device recognition
    (`SpeechRecognition.available()`, `processLocally`) crashed every page in Chromium
    149 (#3403 live check), and every test above replaces the API, so none saw it.
    Only 🎤 uses them since #3470: voice mode needs the deck's speech service."""
    from conftest import async_playwright
    from test_inject import _live_server, _web_app

    from agentdeck import meta_chat

    app = with_box(_web_app(tmp_path), "codex:test:sid")
    app.state.db.record_deck_chat_start("first", meta_chat.FIRST)
    tie(app.state.app_state.budget_db, "first", "codex:test:sid")
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(service_workers="block")
        page = await context.new_page()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.wait_for_timeout(500)
        await page.locator("form.chat-writer [data-speech-button]").click(timeout=5000)
        await page.wait_for_timeout(500)
        alive = await page.evaluate("1 + 1")
        await browser.close()

    assert alive == 2


def test_phrases_kept_at_once_lose_no_line(tmp_path):
    """Kept phrases (#3934): each runs in its own thread, and one rewriting the log to
    expire old lines must not drop a line another appends meanwhile."""
    import threading

    from agentdeck.web import routes_speech

    rush = tmp_path
    (rush / "kept.jsonl").write_text(json.dumps({"at": 1.0, "id": "old"}) + "\n")
    writers = [
        threading.Thread(
            target=routes_speech._write_kept,
            args=(rush, {"id": f"r{n}"}, b"RIFF", 86400),
        )
        for n in range(8)
    ]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    rushed = [json.loads(line)["id"] for line in (rush / "kept.jsonl").read_text().splitlines()]
    assert sorted(rushed) == [f"r{n}" for n in range(8)]
    assert len(list(rush.glob("*.wav"))) == 8


@shipped("scripts/speech_bench.py")
def test_the_speech_bench_scores_models_quiet_and_noisy_apart(tmp_path):
    """``scripts/speech_bench.py`` (#3934): a reading pairs its spoken phrases with the
    list, each phrase lands in its noise band, and a candidate beats the live service
    only with fewer noisy errors, quiet within two words and a quick median."""
    import importlib.util

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    spec = importlib.util.spec_from_file_location("speech_bench", scripts / "speech_bench.py")
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)

    # A reading pairs every phrase, one Silero heard no speech in too: in noise that
    # is a real line missed, and dropping it would shift the rest (#3934 review). The
    # unscored everyday list leaves room noise out.
    kept = tmp_path / "kept"
    kept.mkdir()
    for number, (text, audio, snr) in enumerate(
        [("Stop.", b"RIFFs", 25.0), ("", b"RIFFs", 4.0), ("", b"RIFF", None)]
    ):
        (kept / f"k{number}.wav").write_bytes(audio)
        with (kept / "kept.jsonl").open("a") as log:
            line = {"at": 10 + number, "id": f"k{number}", "text": text, "snr_db": snr}
            log.write(json.dumps(line) + "\n")
    # A phrase heard whole after its early pass keeps one line, whichever lands first:
    # an early pass that timed out on the page may still be written after (#4540).
    with (kept / "kept.jsonl").open("a") as log:
        for line in ({"at": 13, "id": "w1", "text": "Go.", "replaces": "late"},
                     {"at": 13.5, "id": "late", "text": "G"},
                     {"at": 14, "id": "w2", "text": "Go.", "replaces": "e2"}):
            log.write(json.dumps(line) + "\n")
            (kept / f"{line['id']}.wav").write_bytes(b"RIFF")
    whole = ["k0", "k1", "k2", "w1", "w2"]
    assert [line["id"] for line in bench.kept_between(kept, 0, 99)] == whole
    lines = bench.kept_between(kept, 0, 12.5)
    listed = [("en", "Stop."), ("fi", "Seis."), ("fi", "Ei.")]
    rows = bench.pair(listed, lines, set())
    assert [(row["id"], row["said"], row["band"]) for row in rows] == [
        ("k0", "Stop.", "quiet"), ("k1", "Seis.", "loud"), ("k2", "Ei.", "unknown")
    ]
    # A middle line never captured is refused, not scored against the next line's
    # words, until the reading names it (#3934 review).
    four = [*listed[:1], ("en", "Go."), *listed[1:]]
    with pytest.raises(ValueError, match="3 phrases kept for 4 lines"):
        bench.pair(four, lines, set())
    window = "2026-11-02T08:10/2026-11-02T08:25#2"
    assert bench.missing_lines(window) == {2} and bench.missing_lines("a/b") == set()
    assert bench.reading(window)[1] == bench.when("2026-11-02T08:25")
    assert [row["said"] for row in bench.pair(four, lines, {2})] == ["Stop.", "Seis.", "Ei."]
    # Everyday phrases keep the ones Silero found no speech in, marked as such.
    everyday = bench.everyday_rows(lines, kept, lambda audio: audio.endswith(b"s"))
    assert [(row["id"], row["speech"]) for row in everyday] == [
        ("k0", True), ("k1", True), ("k2", False)
    ]
    for row in everyday:
        row.update({"new": "", "new_s": 0.5})
    assert "| k2 (no speech found) |  · 0.50 s |" in bench.report([], everyday, ["new"], "day")
    assert [bench.band(v) for v in (20.0, 19.9, 10.0, 9.9, None, True)] == [
        "quiet", "some", "some", "loud", "unknown", "unknown"
    ]
    groups = [group for group, _ in bench.load_phrases()]
    assert (groups.count("en"), groups.count("fi"), groups.count("mix")) == (10, 10, 25)
    assert bench.words("Open Agent Deck, the pull-request!") == [
        "open", "agentdeck", "the", "pullrequest"
    ]
    assert bench.errors(["a", "b", "c"], ["a", "x", "c", "d"]) == 2
    assert bench.terms_in("Avaa AgentDeckin speech server") == {"AgentDeck", "speech server"}

    def row(noise, said, live, new):
        return {"band": noise, "said": said, "live": live, "live_s": 0.6,
                "new": new, "new_s": 0.9}

    rows = [
        row("quiet", "Merge it now.", "merge it now", "merge it now"),
        row("loud", "Tee pull request.", "Tee pull quest", "Tee pull request"),
    ]

    def judged():
        return bench.verdict({m: bench.score(rows, m) for m in ("live", "new")}, "new")

    assert judged().startswith("**beats**")
    assert "| new | 0.0 | – | 0.0 | 2/2 | 0.90 |" in bench.report(rows, [], ["live", "new"], "car")
    rows[0]["new"] = "merge a bit now"  # two words worse in quiet still passes
    assert judged().startswith("**beats**")
    rows[0]["new"] = "merge a bit of it now"
    assert "✗ quiet" in judged()
    rows[0]["new"], rows[1]["new"] = "merge it now", "Tee pull quest"
    assert "✗ noisy" in judged()
    rows[1]["new"], rows[0]["new_s"], rows[1]["new_s"] = "Tee pull request", 2.0, 2.0
    assert "✗ median" in judged()
    rows[1]["band"] = "quiet"
    assert judged() == "no noisy phrases to judge on"
    # Noise removal before a model counts in each phrase's time (#3934 review), and
    # every cell shows its phrase's seconds.
    timed = [{"id": "k0"}, {"id": "k1"}]
    audio = {"k0": b"hei", "k1": b"moi"}
    bench.transcribe_all(timed, "new", bytes.decode, audio, {"k0": 1.25})
    assert [row["new"] for row in timed] == ["hei", "moi"]
    assert timed[0]["new_s"] >= 1.25 > timed[1]["new_s"]
    assert bench.heard({"new": "a|b", "new_s": 1.254}, "new") == "a/b · 1.25 s"
    # The live service is asked as voice mode asks it: the language of the last words
    # heard rides along, chosen by the words over the model's call, a phrase with no
    # words keeps it, and each reading starts over (#3934 review).
    asked = []
    replies = iter([
        {"text": "Tee issue.", "language": "fi"},
        {"text": "", "language": "en"},
        {"text": "Merge it.", "language": "fi"},
        {"text": "Ok.", "language": "en"},
    ])

    def post(path, audio):
        asked.append(path)
        return next(replies)

    live = bench.live_runner("", "", post)
    rows = [{"id": "k0", "session": 1}, {"id": "k1", "session": 1}, {"id": "k2", "session": 1}]
    rows.append({"id": "k3", "session": 2})
    bench.transcribe_all(rows, "live", live, dict.fromkeys(["k0", "k1", "k2", "k3"], b""), {})
    assert [row["live"] for row in rows] == ["Tee issue.", "", "Merge it.", "Ok."]
    assert asked == [
        "/transcribe", "/transcribe?language=fi", "/transcribe?language=fi", "/transcribe"
    ]
    assert bench.next_hint("Merge it.", "fi") == "en"
    assert bench.next_hint("Selvä, tee se.", "en") == "fi"
    assert bench.next_hint("42", "fi") == "fi" and bench.next_hint("42", "") == "en"
    pinned = bench.live_runner("", "fi", lambda path, audio: asked.append(path) or {"text": ""})
    pinned(b"RIFF")
    assert asked[-1] == "/transcribe?only=fi"


def test_status_marks_a_chat_kept_working_only_by_background_work():
    """#3529: voice mode reads a reply whose turn ended with a helper agent still running."""
    from dataclasses import replace

    from fastapi.templating import Jinja2Templates

    from agentdeck.models import Session, SessionStatus
    from agentdeck.web import render

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    status = render.SESSION_FRAGMENTS_BY_NAME["status"]
    turn = Session(
        key="claude_code:main:sid",
        account_key="claude_code:main",
        session_id="sid",
        status=SessionStatus.LIVE,
        thinking=True,
        activity="Working",
    )
    # The chat's own turn ended; the deck still shows it working through a helper
    # agent or a queued job it counts as the chat's (the live case on #3529).
    ended = replace(turn, thinking=False, activity=None)
    seen: dict = {}
    tags = []
    for current, effective in (
        (turn, turn),
        (replace(turn, activity="Background agent"),) * 2,
        (replace(turn, activity="Background task"),) * 2,
        (ended, replace(ended, thinking=True, activity="Working")),
        (turn, turn),
        # A turn just started: busy from its first writes before the snapshot says
        # the chat is thinking, with no background work. Not ended.
        (ended, ended),
    ):
        view = render.SessionView(current=current, effective=effective, busy=True)
        tags.append((status.changed(view, seen), status.render(templates, view)))

    assert [changed for changed, _ in tags] == [True, True, False, False, True, False]
    assert "data-background" not in tags[0][1] + tags[4][1] + tags[5][1]
    assert all('class="status-tag thinking" data-background>' in html for _, html in tags[1:4])


@shipped("scripts/speech_server.py")
def test_the_speech_service_reports_quiet_and_drains_on_stop(tmp_path):
    """What the deploy reads before restarting it (#5323): the requests being answered
    besides the asking one, and seconds since the last voice request, reading aloud
    included; and a stop that finishes what it is answering before it exits."""
    from types import SimpleNamespace
    from unittest import mock

    server = _speech_server(tmp_path / "s.sock")
    module = server.module

    def ask(method: str, path: str, body: bytes = b"") -> dict | bytes:
        transport = httpx.HTTPTransport(uds=str(tmp_path / "s.sock"))
        with httpx.Client(transport=transport, timeout=5) as client:
            reply = client.request(method, f"http://speech{path}", content=body)
        return reply.json() if path == "/status" else reply.content

    try:
        first = ask("GET", "/status")
        ask("POST", "/say", json.dumps({"text": "hei"}).encode())
        after = ask("GET", "/status")
    finally:
        server.shutdown()
    assert first["in_flight"] == 0 and first["voice_quiet_s"] is None
    assert first["engine"] == "parakeet"  # the speech status is still all there
    assert after["voice_quiet_s"] == 0
    assert set(module.VOICE_PATHS) == {"/transcribe", "/talk", "/warm", "/say"}
    # The drain waits for the requests being answered, up to its limit.
    busy = SimpleNamespace(in_flight=1)
    clock = iter([0.0, 0.0, 0.1, 0.2])
    with (
        mock.patch.object(module.time, "monotonic", lambda: next(clock, 99.0)),
        mock.patch.object(module.time, "sleep", lambda s: setattr(busy, "in_flight", 0)),
    ):
        assert module.SpeechServer.drain(busy, 60)
    stuck = SimpleNamespace(in_flight=1)
    with mock.patch.object(module.time, "sleep", lambda s: None):
        assert not module.SpeechServer.drain(stuck, 0.01)
    # Both read in one go under the lock their writers take: a voice request ending
    # between the two reads can no longer look gone and long done at once.
    held = SimpleNamespace(now=False)

    class Lock:
        def __enter__(self):
            held.now = True

        def __exit__(self, *exc):
            held.now = False

    class Watched:
        in_flight_lock = Lock()

        def __getattr__(self, name):
            assert held.now, f"{name} read outside the lock"
            return {"voice_done_at": 5.0, "in_flight": 1}[name]

    with mock.patch.object(module.time, "monotonic", lambda: 7.0):
        assert module.SpeechServer.activity(Watched()) == {"in_flight": 0, "voice_quiet_s": 2}
    marked = SimpleNamespace(in_flight_lock=Lock())

    def stamp() -> float:
        assert held.now, "voice_done_at set outside the lock"
        return 9.0

    with mock.patch.object(module.time, "monotonic", stamp):
        module.SpeechServer.voice_done(marked)
    assert marked.voice_done_at == 9.0
    source = (Path(__file__).resolve().parents[1] / "scripts/speech_server.py").read_text()
    assert "signal.signal(signal.SIGTERM, lambda *_: stopping.set())" in source
    assert "while not stopping.is_set():" in source and "drained = server.drain()" in source
