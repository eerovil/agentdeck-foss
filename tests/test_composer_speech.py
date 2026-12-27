"""Dictation into the chat composer (#2456): the browser listens, the draft only grows."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import struct
import time
from pathlib import Path
from urllib.parse import quote, unquote_plus

import httpx
import pytest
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

    from agentdeck import voice_helper

    app = _web_app(tmp_path, max_message_chars=500)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
        chat = (await client.get("/sessions/codex:test:sid")).text
        # A chat voice mode was used in links to what its fast agent heard and said (#3475).
        voice_helper._save("codex:test:sid", {
            "at": 1.0, "heard": "Fix the log in bag.", "aloud": ["Reading the logs."],
            "outcome": "answered", "reply": "SAY: On it.\nRELAY: Fix the login bug.",
            "say": "On it.", "relay": "Fix the login bug.", "fresh": True, "ms": 900,
            "id": "a"})
        voice_helper._save("codex:test:sid", {
            "at": 1.5, "sent_for": "a", "sent": None, "how": "not sent: sent by hand"})
        voice_helper._save("codex:test:sid", {
            "at": 2.0, "heard": "Thanks for watching.", "aloud": [], "outcome": "answered",
            "reply": "SAY:\nRELAY: NONE", "say": "", "relay": None, "fresh": False, "ms": 700})
        voice_helper._save("codex:test:sid", {
            "at": 3.0, "heard": "Agent Dick", "aloud": [], "outcome": "timed out",
            "reply": None, "say": None, "relay": "Agent Dick", "fresh": False, "ms": 6000})
        # The fast agent spoke for a quiet chat (#3799); its line for a phrase is held,
        # and said only if the chat stays quiet: here the chat spoke first.
        voice_helper._save("codex:test:sid", {
            "at": 4.0, "narrated": ["Bash: pytest -q"], "quiet": 5, "outcome": "answered",
            "reply": "SAY: Running the tests.", "say": "Running the tests.", "fresh": False,
            "ms": 800, "id": "n"})
        voice_helper._save("codex:test:sid", {"at": 4.1, "spoken_for": "n",
                                              "spoken": "Running the tests."})
        voice_helper._save("codex:test:sid", {
            "at": 5.0, "heard": "Check the logs.", "aloud": [], "outcome": "answered",
            "reply": "SAY: The logs.\nRELAY: Check the logs.", "say": "The logs.",
            "relay": "Check the logs.", "fresh": False, "ms": 700, "id": "h", "held": True})
        # Its waits, the chat's own two parts included (#4360).
        voice_helper._save("codex:test:sid", {"at": 5.5, "timing_for": "h", "timing": {
            "words": 1400, "sent": 2400, "pressed": 3500, "shown": 10900, "voice": 11850,
            "agent": 3000, "answer": 3900, "early": "checked"}})
        # Words the page heard and let go of, and why (#4825).
        dropped = await client.post("/api/voice/sent", json={
            "session_key": "codex:test:sid", "id": "d", "dropped": "Harvest.",
            "why": "the name alone, misheard"})
        # AirPods press records from the Android app and the page (#5003); a row
        # without words, and one from a day away, are skipped or timed now.
        pressed = await client.post("/api/voice/sent", json={
            "session_key": "codex:test:sid", "id": "p", "press": [
                {"source": "app", "n": 3, "at": 0, "what": "key received",
                 "audio": "in communication", "route": "AirPods Pro (8)"},
                {"source": "page", "n": 3, "what": "finished the message"},
                {"source": "app", "n": 4}, "junk"]})
        voiced = (await client.get("/sessions/codex:test:sid")).text
        log_page = (await client.get("/sessions/codex:test:sid/voice-log")).text
        front = (await client.get("/")).text
        settings = (await client.get("/settings")).text
        # A speech service listening for English only (#3417), then for either
        # language, the default with the Parakeet engine (#3509).
        globals_ = app.state.templates.env.globals
        globals_["host_speech"] = True
        globals_["speech_language"] = "en"
        english = (await client.get("/sessions/codex:test:sid")).text
        host_settings = (await client.get("/settings")).text
        globals_["speech_language"] = "auto"
        either = (await client.get("/sessions/codex:test:sid")).text
        # An owner who always speaks Finnish (#3525).
        globals_["speech_language"] = "fi"
        finnish = (await client.get("/sessions/codex:test:sid")).text

    assert "voice-log" not in chat
    assert dropped.status_code == 204
    assert pressed.status_code == 204
    presses = re.findall(r'<section class="voice-log-phrase voice-log-press".*?</section>',
                         log_page, re.S)
    presses = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", p)).strip() for p in presses]
    assert len(presses) == 2, presses
    assert any("press 3 · app: key received" in p
               and "Audio in communication · AirPods Pro (8)" in p for p in presses), presses
    assert any("press 3 · page: finished the message" in p for p in presses), presses
    lost = re.findall(r'<section class="voice-log-phrase voice-log-dropped".*?</section>',
                      log_page, re.S)
    assert len(lost) == 1 and "Harvest." in lost[0]
    assert "not sent</strong>: the name alone, misheard" in lost[0]
    assert log_page.index("voice-log-dropped") < log_page.index("Check the logs.")
    assert 'href="/sessions/codex:test:sid/voice-log"' in voiced
    phrases = re.findall(r'<section class="voice-log-phrase".*?</section>', log_page, re.S)
    assert ["Agent Dick" in phrases[1], "Thanks" in phrases[2], "bag" in phrases[3]] == [
        True] * 3
    assert "<strong>timed out</strong>" in phrases[1] and "not reported" in phrases[1]
    narrated = re.findall(r'<section class="voice-log-phrase voice-log-narrated".*?</section>',
                          log_page, re.S)
    assert len(narrated) == 1 and "agent quiet 5 s" in narrated[0]
    assert "Bash: pytest -q" in narrated[0]
    assert re.search(r"Spoken</span> Running the tests\.", narrated[0])
    assert log_page.index("voice-log-narrated") < log_page.index("Agent Dick")
    held = phrases[0]
    assert "Check the logs." in held and "Proposed</span> The logs." in held
    # Where its time went, and the recent median and slowest (#4360).
    assert "answer heard 11.8 s after speech" in held
    timing_line = held.split('class="voice-log-timing"', 1)[1].split("</p>")[0]
    timing_line = re.sub(r"<[^>]+>", "", timing_line)
    assert re.search(r"Agent takes it 3\.0 s · Agent answers 3\.9 s · Answer to the page "
                     r"0\.5 s · Voice made 0\.9 s · Total 11\.8 s", timing_line)
    # How its words were made, beside its time, and counted over the recent ones (#4540).
    assert timing_line.rstrip().endswith("· early pass, tail checked"), timing_line
    ways = log_page.split('class="voice-log-early-summary"', 1)[1].split("</table>", 1)[0]
    assert re.sub(r"<[^>]+>|\s+", " ", ways).split("Median", 1)[1].split() == [
        "early", "pass,", "tail", "checked", "1", "1.4", "s"
    ]
    summary = log_page.split('class="voice-log-timing-summary"', 1)[1].split("</section>", 1)[0]
    assert re.search(r"<td>Total</td>\s*<td>11\.8 s</td>\s*<td>11\.8 s</td>", summary)
    assert log_page.index("voice-log-timing-summary") < log_page.index("Check the logs.")
    assert "nothing: the chat spoke first" in held and "Said</span>" not in held
    assert "not meant for the chat" in phrases[2]
    assert "🔊 Reading the logs." in phrases[3] and "Fix the login bug." in phrases[3]
    # What the helper proposed is told apart from what the page really sent.
    assert "<em>not sent: sent by hand</em>" in phrases[3]
    # The chat page carries only its own composer: the new-chat form left it with its
    # chat list (#2603) and is checked on the front page below. New work's appears
    # only when the host has an issue board, so it is left out here and checked
    # against a fixed board below (#2464).
    outside_new_work = re.sub(
        r'<(details|dialog) class="new-chat new-work.*?</\1>', "", chat, flags=re.S
    )
    assert outside_new_work.count("data-speech-button") == 1
    assert 'class="speech-control"' in chat.split('class="inject-form"', 1)[1]
    assert 'id="new-chat-message"' in front and "data-speech-button" in front
    assert "data-speech-lang-setting" in settings
    assert '<option value="fi-FI">Suomi</option>' in settings
    assert "composer_speech.js" in chat
    # Voice mode (#3401): the chat composer alone, carrying the line its sends add,
    # and only with a speech service (#3470).
    assert "data-voice-button" not in chat and "data-host-speech" not in chat
    voice = re.sub(r'<(details|dialog) class="new-chat new-work.*?</\1>', "", english, flags=re.S)
    assert voice.count("data-voice-button") == 1
    # Pocket mode's 🌙 sits beside 🎧 (#4792), and its script with voice mode's.
    assert voice.count("data-pocket-button") == 1 and "pocket_mode.js" in english
    assert 'data-voice-line="(Voice mode: before your first tool call' in english
    assert 'data-voice-unheard="(Voice mode: when the person said this' in english
    assert 'data-voice-short="(Voice mode: this short yes or no' in english
    assert "voice_mode.js" in english
    # How long it listens with no words is a setting (#3424), 15 s unless changed.
    assert 'data-voice-idle-seconds="15"' in english
    assert "data-voice-line-fi" not in english
    # 🎤 listens through the host too (#3422), and /settings says so.
    assert 'class="speech-control" data-host-speech' in english
    assert "speech model does the listening" in " ".join(host_settings.split())
    assert "speech model does the listening" not in " ".join(settings.split())
    assert 'data-voice-line-fi="(Voice mode:' in either
    assert "data-voice-language" not in either
    assert 'data-voice-line-fi="(Voice mode: before your first tool call' in finnish
    assert 'data-voice-language="fi"' in finnish


def test_the_chat_view_shows_a_mark_instead_of_the_voice_line():
    """The agent receives the voice-mode line; the person sees 🎧 in its place (#3401)."""
    from agentdeck.voice_mode import (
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
    from agentdeck.voice_mode import ASK_VOICE_LINE_FI, DECK_VOICE_LINE, DECK_VOICE_LINE_FI

    for deck in (DECK_VOICE_LINE, DECK_VOICE_LINE_FI, ASK_VOICE_LINE_FI):
        assert "numbering the options" not in deck and "Never number the choices" in deck
        assert "a plain yes to what you recommended is one" in deck
        assert display_chat_message(f"Lisää testi\n\n{deck}") == "Lisää testi 🎧"
    assert "numbering the options" in VOICE_LINE and "numbering the options" in VOICE_LINE_FI
    old_helper = "(Voice mode: open" + VOICE_LINE_FI.partition("then work. Open")[2]
    assert old_helper in OLD_VOICE_LINES
    five = (
        "(Voice mode: if this will take more than about 5 seconds, first send one short "
        'sentence starting "🔊" saying what you are starting, then work. Open your final '
        'reply with one paragraph starting "🔊" — at most 6 short spoken sentences, no '
        "code, paths or links; put everything else after it.)"
    )
    from agentdeck.voice_mode import _FINNISH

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
    from agentdeck.voice_mode import ANSWER_LINE, ANSWER_LINE_FI, OLD_ANSWER_LINES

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
    # Spoken words that picked no option (#4927) fit the same envelope, quotes and all.
    from agentdeck.voice_mode import free_answer

    said = free_answer('What do you "think"?')
    result = (
        f'The user answered: "Ship it?"="{said}". Read the answers carefully — they may '
        "request clarification, changes, or that you not proceed — and follow what they "
        "actually say."
    )
    assert _askuserquestion_answer(result) == f"Ship it?: {said}"


async def test_the_decks_own_messages_ask_for_a_spoken_answer_in_voice_mode(monkeypatch):
    """While a chat's page has voice mode on, a message the deck sends it (a wake-on,
    say) carries the voice line, Finnish for an owner who always speaks it, so its
    reply is spoken and in the voice's language (#3875). A person's held message
    already has the page's line; a closed page or an ended spell is not voice mode."""
    from types import SimpleNamespace

    from agentdeck import voice_helper
    from agentdeck.deck_notices import notice_kind
    from agentdeck.events import EventBus
    from agentdeck.state import chat_topic
    from agentdeck.voice_mode import (
        DECK_VOICE_LINE,
        DECK_VOICE_LINE_FI,
        VOICE_LINE,
        VOICE_LINE_FI,
        deck_line,
        without_voice_line,
    )
    from agentdeck.web.work_view import voice_mode_on

    text = "AgentDeck wake-on: pull request a/b#1 was merged."
    roomy = {"deck_chat": False, "too_long": lambda _text: False}
    assert deck_line("wake-on:7", text, voice_on=True, language="fi", **roomy) == VOICE_LINE_FI
    assert deck_line("work-event:7", text, voice_on=True, language="", **roomy) == VOICE_LINE
    assert deck_line("action-1", text, voice_on=True, language="fi", **roomy) == ""
    assert deck_line("wake-on:7", text, voice_on=False, language="fi", **roomy) == ""
    # The deck chat gets its own line, with no numbered options (#6354).
    deck = {**roomy, "deck_chat": True, "voice_on": True}
    assert deck_line("wake-on:7", text, language="fi", **deck) == DECK_VOICE_LINE_FI
    assert deck_line("wake-on:7", text, language="", **deck) == DECK_VOICE_LINE
    tight = {"deck_chat": False, "too_long": lambda sent: len(sent) > len(text) + 10}
    assert deck_line("wake-on:7", text, voice_on=True, language="fi", **tight) == ""
    # Its record still names it the deck's, with the line on the end.
    sent = f"{text}\n\n{VOICE_LINE_FI}"
    assert without_voice_line(sent) == text and without_voice_line(text) == text
    assert notice_kind(sent, {text: [("wake-on:7", None)]}) == "wake-on"

    async def started(_app, _agent):
        return None

    monkeypatch.setattr(voice_helper, "_start", started)  # no fast agent here
    state = SimpleNamespace(bus=EventBus(), chat_identity_key=lambda key: "chat:deck")
    keys = ("chat-1", "claude_code:main:new-leg")
    await voice_helper.warm(None, "claude_code:main:old-leg", "run-1")
    assert not voice_mode_on(state, keys)  # no page open
    with state.bus.subscribe(chat_topic("chat:deck")):
        assert voice_mode_on(state, keys)  # an earlier leg's page, the same chat
        await voice_helper.end("claude_code:main:old-leg", "run-0")  # an older spell
        assert voice_mode_on(state, keys)
        # A second tab on the same chat, which ends first: the first stays on.
        await voice_helper.warm(None, "claude_code:main:old-leg", "run-2")
        await voice_helper.end("claude_code:main:old-leg", "run-2")
        assert voice_mode_on(state, keys)
        await voice_helper.end("claude_code:main:old-leg", "run-1")
        assert not voice_mode_on(state, keys)
        await voice_helper.warm(None, "claude_code:main:old-leg", "run-1")  # late
        assert not voice_mode_on(state, keys)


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
        early = []
        hints = []
        owners = []

        def transcribe(self, data, previous="", only="", early_s=None, hint="", owner=False,
                       mic=""):
            self.hints.append(hint)
            self.owners.append((owner, mic))
            if not data.startswith(b"RIFF"):
                raise ValueError("expected 16-bit PCM")
            if early_s is not None:
                self.early.append(early_s)
                # Audio ending in ``R`` has no speech past its early pass (#4540).
                if data.endswith(b"R"):
                    return {"reuse": True, "text": "", "language": "fi", "seconds": 0.01}
            self.previous.append(previous + only.upper())
            # Audio ending in ``A`` says "Alexa" (#4372).
            text = "Alexa, uuni pois." if data.endswith(b"A") else "hei maailma"
            # Let go of by its voice it has a score, by its loudness alone none (#5628).
            other = {"text": "joo", "score": 0.1 if data.endswith(b"A") else None}
            return {"text": text, "dropped_voice": [other],
                    "language": "fi", "seconds": 0.1, "snr_db": 21.5,
                    "engine": "whisper", "speech_s": 0.84, "whisper": "hei maa ilma",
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
    import array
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
            woken = data.rstrip(b"T").endswith((b"J", b"A"))
            return {"woken": woken, "score": 0.9 if woken else 0.05,
                    "speech_after": data.endswith(b"AA")}

        # The stream (#4539): the real frame-by-frame scoring, with a stand-in model
        # that scores a loud 80 ms frame 0.95 and a very loud one 0.995, and 0.3 one with
        # a loud sound that begins later in it.
        busy = False
        streamed = []

        def stream(self, word, threshold, sure=None):
            if self.busy:
                raise module.Busy("taken")

            class FakeModel:
                def reset(self):
                    pass

                def predict(self, frame):
                    level = abs(int(frame[0]))
                    score = 0.995 if level > 30000 else 0.95 if level > 10000 else 0.01
                    if level <= 10000 < max(frame):
                        score = 0.3
                    return {module.MODELS[word]: score}

            self.streamed.append((word, threshold, sure))
            return module.Stream(
                FakeModel(), module.MODELS[word], threshold, lambda: None,
                decode=lambda data: array.array("h", data),
                sure=sure,
            )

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
    """The page's phrase reaches the host service and its words come back with the
    language heard; text comes back as audio; no service, or a dead one, is a 503 the
    page falls back on; another site cannot use it (#3409)."""
    import sys
    import threading
    from types import SimpleNamespace
    from unittest import mock

    from fastapi import FastAPI

    from agentdeck.config import AppConfig, SpeechConfig
    from agentdeck.web import routes_speech
    from agentdeck.web.routes_speech import router

    # The routes alone: a whole deck app costs this test its time budget.
    app = FastAPI()
    app.include_router(router)
    app.state.config = AppConfig()
    server = _speech_server(tmp_path / "s.sock")
    waker = _wake_server(tmp_path / "w.sock")
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
            unconfigured = await client.post("/api/speech/say", json={"text": "hi"})
            no_status = await client.get("/api/speech/status")
            # The wake word detector (#3476): its answer comes back and is logged
            # beside Whisper's, and a phrase either woke on keeps its audio.
            no_detector = await client.post("/api/speech/wake?id=a1", content=b"RIFF")
            app.state.config.speech.wake_socket = str(tmp_path / "w.sock")
            app.state.config.speech.wake_log_dir = str(tmp_path / "wake")
            app.state.config.speech.wake_threshold = 0.6
            app.state.config.speech.wake_thresholds = {"alexa": 0.9}
            # A recording past its 30 days goes on the next line written, even one
            # that keeps no audio of its own.
            (tmp_path / "wake").mkdir()
            stale = tmp_path / "wake/old.wav"
            stale.write_bytes(b"RIFF")
            month_ago = time.time() - 31 * 86400
            os.utime(stale, (month_ago, month_ago))
            started = await client.post(
                "/api/speech/wake-log", json={"waiting": "start", "spell": "s1"}
            )
            stale_gone = not stale.exists()
            # Which microphone heard it is logged, as the page names it (#4249).
            woke = await client.post(
                "/api/speech/wake?id=a1&mic=AirPods%20Pro%20%C2%B7%20call%0A", content=b"RIFF..J"
            )
            missed = await client.post("/api/speech/wake?id=b2", content=b"RIFF..x")
            await client.post("/api/speech/wake?id=../c3", content=b"RIFF..x")
            # A reply's moments sent as windows (#3842): only a wake is logged.
            await client.post("/api/speech/wake?window=1", content=b"RIFF..x")
            window_woke = await client.post("/api/speech/wake?window=1", content=b"RIFF..J")
            # A page that names another wake word asks the detector for it; an
            # unknown one goes nowhere.
            alexa = await client.post("/api/speech/wake?word=alexa", content=b"RIFF..J")
            unknown = await client.post("/api/speech/wake?word=siri", content=b"RIFF..J")
            whisper_woke = await client.post(
                "/api/speech/wake-log",
                json={"id": "b2", "text": "Hey Jarvis.", "matched": True, "ms": 812.4},
            )
            unnamed = await client.post("/api/speech/wake-log", json={"text": "hi"})
            bad_spell = await client.post("/api/speech/wake-log", json={"waiting": "go"})
            await client.post("/api/speech/wake-log", json={"waiting": "stop", "spell": "s1"})
            bad_carry = await client.post("/api/speech/wake-log", json={"carry": "go"})
            carry = await client.post(
                "/api/speech/wake-log",
                json={"carry": "paused", "kiosk": "room_1", "audio": "suspended"},
            )
            app.state.config.speech.socket = str(tmp_path / "s.sock")
            # English only: the host transcribes as English, whatever the page last
            # heard (#3417).
            app.state.config.speech.language = "en"
            english = await client.post(
                "/api/speech/transcribe?language=fi", content=b"RIFF....WAVE"
            )
            app.state.config.speech.language = "auto"
            # A voice request long on its way is logged with how long (#4981): its id
            # starts with the page's clock in base-36 ms. A fresh one, an id of
            # another shape, or a wrong phone clock days off log nothing.
            def page_id(seconds_ago):
                ms = int((time.time() - seconds_ago) * 1000)
                digits = ""
                while ms:
                    ms, digit = divmod(ms, 36)
                    digits = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + digits
                return digits + "x1y2z3"

            sent = [page_id(72), page_id(2), page_id(3 * 86400), "k1", "zzzzzzzzzz"]
            with mock.patch.object(routes_speech.log, "warning") as warned:
                for made in sent:
                    routes_speech._log_late(
                        SimpleNamespace(query_params={"made": made}), "transcribe"
                    )
                routes_speech._log_late(
                    SimpleNamespace(query_params={"made": page_id(40)[:8]}), "transcribe"
                )
                # A phrase's id is named as its recording starts: a long wake phrase
                # sent at once is not late (#4981 review).
                routes_speech._log_late(
                    SimpleNamespace(query_params={"id": page_id(30), "made": page_id(0)}),
                    "wake",
                )
            lates = [(call.args[1], round(call.args[3])) for call in warned.call_args_list]
            assert [route for route, _ in lates] == ["transcribe"] * 2
            assert 71 < lates[0][1] < 80 and 39 < lates[1][1] < 48
            # Kept phrases for the speech bench (#3499, #3934): off keeps nothing above;
            # on keeps the audio, words, source and noise reading, drops audio past its
            # days, and never keeps a probe of a phrase still being said.
            kept_off = not (tmp_path / "kept").exists()
            app.state.config.speech.keep_audio_days = 7
            app.state.config.speech.keep_audio_dir = str(tmp_path / "kept")
            (tmp_path / "kept").mkdir()
            old_kept = tmp_path / "kept/old.wav"
            old_kept.write_bytes(b"RIFF")
            os.utime(old_kept, (time.time() - 8 * 86400,) * 2)
            # The words go with their audio: a line past the days is dropped, one
            # inside them stays (#3934).
            (tmp_path / "kept/kept.jsonl").write_text(
                json.dumps({"at": time.time() - 7 * 86400 - 60, "id": "gone"}) + "\n"
                + json.dumps({"at": time.time() - 7 * 86400 + 60, "id": "stays"}) + "\n"
            )
            heard = await client.post(
                "/api/speech/transcribe?id=k1&source=voice&mic=" + "m" * 90,
                content=b"RIFF....WAVE",
            )
            await client.post("/api/speech/transcribe?id=k2&source=probe", content=b"RIFF..")
            # A folder it cannot write to costs the phrase nothing (#3934).
            app.state.config.speech.keep_audio_dir = str(tmp_path / "kept/kept.jsonl")
            talk = [(await client.post("/api/speech/talk", content=data)).json()
                    for data in (b"RIFF..T", b"RIFF..N")]
            no_talk = await client.post("/api/speech/talk", content=b"")
            unkept = await client.post("/api/speech/transcribe?id=k3", content=b"RIFF....WAVE")
            app.state.config.speech.keep_audio_days = 0
            # Voice mode turning on loads the speech model behind the reply (#3766).
            warm = await client.post("/api/voice/warm", json={})
            while routes_speech._stt_warming:
                await asyncio.sleep(0.005)
            # Whether a slow phrase is waiting on the model loading (#3722).
            loading = await client.get("/api/speech/status")
            # The language heard last rides along; anything else is not passed on.
            await client.post("/api/speech/transcribe?language=fi", content=b"RIFF....WAVE")
            await client.post("/api/speech/transcribe?language=x%26y", content=b"RIFF....WAVE")
            garbled = await client.post("/api/speech/transcribe", content=b"not audio")
            # An "Alexa" wake counts only when speech recognition hears the name too
            # (#4372): noise the detector woke on is not woken, the name is, and a
            # phrase going on after it carries its words, kept for the bench.
            app.state.config.speech.keep_audio_days = 7
            app.state.config.speech.keep_audio_dir = str(tmp_path / "kept-wake")
            alexa_noise = await client.post("/api/speech/wake?id=n1&word=alexa", content=b"RIFF..J")
            alexa_said = await client.post(
                "/api/speech/wake?id=n2&word=alexa&language=fi", content=b"RIFF..A"
            )
            alexa_more = await client.post(
                "/api/speech/wake?id=n3&word=alexa", content=b"RIFF..AA"
            )
            alexa_window = await client.post(
                "/api/speech/wake?window=1&word=alexa", content=b"RIFF..AA"
            )
            # "Hey Jarvis" is not confirmed by default; any word can be. Its wake
            # needs speech heard in the clip instead (#5001).
            jarvis_as_was = await client.post("/api/speech/wake?id=n4", content=b"RIFF..JT")
            app.state.config.speech.wake_confirm = ["jarvis", "alexa"]
            jarvis_noise = await client.post("/api/speech/wake?id=n5", content=b"RIFF..J")
            # An "Alexa" nothing confirms is heard whole as before: only "Hey Jarvis"
            # is the name only (#4788).
            app.state.config.speech.wake_confirm = []
            alexa_unconfirmed = await client.post(
                "/api/speech/wake?id=n6&word=alexa", content=b"RIFF..A"
            )
            app.state.config.speech.wake_confirm = ["jarvis", "alexa"]
            # Voice mode's early pass (#4540): with no speech past its clip the early
            # words stand and the whole phrase is kept apart, naming the early line;
            # heard whole, after the early pass or in place of a failed one, its line
            # replaces the early one; a length no phrase has is not passed on.
            app.state.config.speech.keep_audio_dir = str(tmp_path / "kept-early")
            reused = await client.post(
                "/api/speech/transcribe?early=e1&early_s=0.6123&source=voice&language=fi",
                content=b"RIFF....R",
            )
            tail = await client.post(
                "/api/speech/transcribe?early=e2&early_s=0.6&source=voice", content=b"RIFF..WAVE"
            )
            refused = await client.post(
                "/api/speech/transcribe?id=w3&replaces=e3&source=voice", content=b"RIFF..WAVE"
            )
            bogus = await client.post(
                "/api/speech/transcribe?id=w4&early=e4&early_s=nan", content=b"RIFF....R"
            )
            await client.post("/api/speech/transcribe?id=w5&early_s=99", content=b"RIFF....R")
            app.state.config.speech.keep_audio_days = 0
            spoken = await client.post(
                "/api/speech/say", json={"text": "Valmis.", "language": "fi"}
            )
            await client.post("/api/speech/say", json={"text": "Done.", "language": "sv"})
            # The voice is the deck's setting, so it changes with no code change (#3455).
            app.state.config.speech.voice_en = "en_US-joe-medium"
            await client.post("/api/speech/say", json={"text": "Hi.", "language": "en"})
            cross = await client.post(
                "/api/speech/say", json={"text": "hi"}, headers={"sec-fetch-site": "cross-site"}
            )
            # "Hey Jarvis" woke on sound with no speech in it (#5001): not woken, and
            # the line and the audio are kept to look at.
            app.state.config.speech.wake_confirm = ["alexa"]
            # The check's 1 s bound, widened: a loaded test host can stall the fake
            # service past it, and the wake would then count unchecked (#5118).
            with mock.patch.object(routes_speech, "WAKE_SPEECH_TIMEOUT_S", THREAD_WAIT_S):
                jarvis_silent = await client.post("/api/speech/wake?id=n7", content=b"RIFF..J")
                jarvis_silent_window = await client.post(
                    "/api/speech/wake?window=1", content=b"RIFF..J"
                )
            app.state.config.speech.socket = str(tmp_path / "gone.sock")
            dead = await client.post("/api/speech/transcribe", content=b"RIFF....WAVE")
            # A speech service that cannot be reached confirms no "Alexa" (#4372).
            dead_alexa = await client.post("/api/speech/wake?word=alexa", content=b"RIFF..A")
            # ...but lets "Hey Jarvis" wake unchecked (#5001), as does one too slow.
            dead_jarvis = await client.post("/api/speech/wake?id=n8", content=b"RIFF..J")

            async def stuck(*args, **kwargs):
                await asyncio.sleep(5)

            with (
                mock.patch.object(routes_speech, "_forward", stuck),
                mock.patch.object(routes_speech, "WAKE_SPEECH_TIMEOUT_S", 0.01),
            ):
                slow_check = await routes_speech._speech_in(None, b"RIFF..J")

            async def a_list(*args, **kwargs):
                return httpx.Response(200, json=["speech"])

            async def no_field(*args, **kwargs):
                return httpx.Response(200, json={})

            async def a_null(*args, **kwargs):
                return httpx.Response(200, json={"speech": None})

            # A reply that is not an object, or has no yes or no in it, is no answer.
            odd_checks = []
            for odd in (a_list, no_field, a_null):
                with mock.patch.object(routes_speech, "_forward", odd):
                    odd_checks.append(await routes_speech._speech_in(None, b"RIFF..J"))
            dead_status = await client.get("/api/speech/status")
    finally:
        server.shutdown()
        server.server_close()
        waker.shutdown()
        waker.server_close()

    assert unconfigured.status_code == 503
    assert (no_status.status_code, dead_status.status_code) == (503, 503)
    assert loading.json() == {"loaded": False}
    assert no_detector.status_code == 503
    # "Hey Jarvis" is never heard as words (#4788): the page listens after it.
    assert woke.json() == {
        "woken": True, "score": 0.9, "speech_after": False, "name_only": True
    }
    assert missed.json()["woken"] is False
    later = [0.9, 0.6, 0.6, 0.9, 0.6]
    assert waker.detector.thresholds == [0.6] * 5 + [0.9] * 5 + [0.6] * 2 + later
    assert waker.detector.words == ["jarvis"] * 5 + ["alexa"] * 5 + ["jarvis"] * 2 + [
        "alexa" if threshold == 0.9 else "jarvis" for threshold in later
    ]
    # With no speech service to ask, nothing heard the name: no wake (#4372).
    assert alexa.json()["woken"] is False and unknown.status_code == 400
    # Only a confirm whose words are not sent on is told to expect the name.
    # In order: noise, the name, the name with more after it, and a window.
    first = server.speech.hints.index("Alexa")
    assert server.speech.hints[first:first + 4] == ["Alexa", "Alexa", "", "Alexa"]
    assert server.speech.hints.count("Alexa") == 3
    assert dead_alexa.json() == {"woken": False, "score": 0.9, "speech_after": False}
    assert alexa_noise.json() == {"woken": False, "score": 0.9, "speech_after": False}
    assert alexa_said.json() == {"woken": True, "score": 0.9, "speech_after": False}
    more_heard = alexa_more.json()["heard"]
    # The speech service's own time rides along for voice mode's timings (#4360).
    assert isinstance(more_heard.pop("ms"), int)
    assert more_heard == {
        "text": "Alexa, uuni pois.", "language": "fi", "speech_s": 0.84, "other_voice": True,
        "segments": [{"text": "hei", "unsure": False}, {"text": "maailma", "unsure": True}],
    }
    assert alexa_more.json()["woken"] is True and alexa_more.json()["speech_after"] is True
    assert alexa_window.json() == {"woken": True, "score": 0.9, "speech_after": True}
    assert jarvis_as_was.json()["woken"] is True and jarvis_noise.json()["woken"] is False
    assert jarvis_silent.json() == {"woken": False, "score": 0.9, "speech_after": False}
    assert jarvis_silent_window.json()["woken"] is False
    assert dead_jarvis.json()["woken"] is True and slow_check is None and odd_checks == [None] * 3
    assert alexa_unconfirmed.json()["woken"] is True
    assert "name_only" not in alexa_unconfirmed.json()
    assert window_woke.json()["woken"] is True
    assert (whisper_woke.status_code, unnamed.status_code) == (204, 400)
    assert (started.status_code, bad_spell.status_code, stale_gone) == (204, 400, True)
    log_text = (tmp_path / "wake/wake-log.jsonl").read_text()
    lines = [json.loads(line) for line in log_text.splitlines()]
    # A kiosk's pause after a load is logged too (#4684); anything else is not.
    carries = [line for line in lines if line["check"] == "carry"]
    lines = [line for line in lines if line["check"] != "carry"]
    assert bad_carry.status_code == 400 and carry.status_code == 204
    assert [(c["state"], c["kiosk"], c["audio"]) for c in carries] == [
        ("paused", "room_1", "suspended")
    ]
    assert [(line.get("id") or line.get("spell"), line["check"]) for line in lines] == [
        ("s1", "waiting"), ("a1", "detector"), ("b2", "detector"), (None, "detector"),
        (None, "window"), (None, "detector"), ("b2", "whisper"), ("s1", "waiting"),
        ("n1", "detector"), ("n2", "detector"), ("n3", "detector"), (None, "window"),
        ("n4", "detector"), ("n5", "detector"), ("n6", "detector"), ("n7", "detector"),
        (None, "window"), (None, "detector"), ("n8", "detector"),
    ]
    # The log says what was heard, and a wake turned away keeps its audio to look at.
    assert (lines[5]["confirmed"], lines[5]["heard"], lines[5]["woken"]) == (False, None, False)
    assert [(line["woken"], line["confirmed"], line["heard"]) for line in lines[8:12]] == [
        (False, False, "hei maailma"), (True, True, "Alexa, uuni pois."),
        (True, True, "Alexa, uuni pois."), (True, True, "Alexa, uuni pois."),
    ]
    assert all(isinstance(line["confirm_ms"], int) for line in lines[8:12])
    assert "confirmed" not in lines[12] and lines[13]["confirmed"] is False
    assert lines[12]["speech"] is True and "speech" not in lines[13]
    assert "confirmed" not in lines[14] and lines[14]["woken"] is True
    assert (lines[15]["woken"], lines[15]["speech"]) == (False, False)
    assert (lines[16]["woken"], lines[16]["speech"]) == (False, False)
    assert (lines[17]["woken"], lines[17]["confirmed"], lines[17]["heard"]) == (False, False, None)
    assert (lines[18]["woken"], lines[18]["speech"], lines[18]["name_only"]) == (True, None, True)
    assert lines[5]["word"] == "alexa" and lines[1]["word"] == "jarvis"
    assert lines[6]["matched"] is True and lines[6]["ms"] == 812
    assert (lines[1]["mic"], lines[2]["mic"]) == ("AirPods Pro · call", "")
    # The report counts the time really spent waiting, and a phrase the detector
    # never checked makes the switch verdict ineligible.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "wake_report", Path(__file__).resolve().parents[1] / "scripts/wake_report.py"
    )
    wake_report = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wake_report)

    def phrase(woken, text, matched, detector=True, whisper=True):
        found = {}
        if whisper:
            found["whisper"] = {"id": text, "text": text, "matched": matched, "mode": "shadow"}
        if detector:
            found["detector"] = {"id": text, "woken": woken, "score": 0.9, "mode": "shadow"}
        return found

    spells = {
        "s1": {"start": {"at": 0.0}, "stop": {"at": 7200.0}},
        "s2": {"start": {"at": 9000.0}},
    }
    complete = {"p1": phrase(True, "Hey Jarvis.", True), "p2": phrase(False, "Hi", False)}
    printed = wake_report.report(complete, spells)
    assert wake_report.waiting_hours(spells) == (2.0, 1)
    assert "Caught 100%" in printed and "withheld" not in printed
    # Either check missing on a shadow phrase withholds the verdict (owner's rule).
    for missing in ({"detector": False}, {"whisper": False}):
        partial = {**complete, "p3": phrase(True, "Hey Jarvis!", True, **missing)}
        printed = wake_report.report(partial, spells)
        assert "Switch verdict withheld: 1 shadow phrases" in printed
        assert "Caught" not in printed
    assert sorted(path.name for path in (tmp_path / "wake").glob("*.wav")) == [
        "a1.wav", "b2.wav", "n1.wav", "n2.wav", "n3.wav", "n4.wav", "n5.wav", "n6.wav",
        "n7.wav", "n8.wav",
    ]
    # Only the phrase that goes on after the name is kept for the bench, as voice
    # mode's, since the page does not send it again.
    kept_wake = (tmp_path / "kept-wake/kept.jsonl").read_text().splitlines()
    assert [(json.loads(line)["id"], json.loads(line)["source"]) for line in kept_wake] == [
        ("n3", "voice")
    ]
    # The parts, and which Whisper doubted, come along for voice mode to mark (#3817).
    parts = [{"text": "hei", "unsure": False}, {"text": "maailma", "unsure": True}]
    # With the seconds of speech in it, so voice mode can drop a fragment (#3934).
    said = {"text": "hei maailma", "speech_s": 0.84, "segments": parts, "other_voice": False}
    # And how long the host took, for voice mode's timing (#4360).
    assert all(isinstance(r.json().pop("ms", None), int) for r in (english, heard, unkept))
    timeless = [{k: v for k, v in r.json().items() if k != "ms"} for r in (english, heard, unkept)]
    assert timeless == [{**said, "language": "en"}, {**said, "language": "fi"},
                        {**said, "language": "fi"}]
    # Whether a clip holds speech, with nothing transcribed or kept (#4645).
    assert talk == [{"speech": True}, {"speech": False}] and no_talk.status_code == 400
    assert kept_off and sorted(p.name for p in (tmp_path / "kept").glob("*.wav")) == ["k1.wav"]
    kept = [json.loads(line) for line in (tmp_path / "kept/kept.jsonl").read_text().splitlines()]
    assert [(k["id"], k.get("source"), k.get("engine"), k.get("snr_db")) for k in kept] == [
        ("stays", None, None, None), ("k1", "voice", "whisper", 21.5)
    ]
    assert kept[1]["mic"] == "m" * 80 and kept[1]["whisper"] == "hei maa ilma"
    assert (warm.status_code, server.speech.warmed) == (204, 1)
    # Voice mode's requests open its spell, and only `/warm` wakes the keep-warm
    # loop at once (#4874).
    assert server.speech.voiced.count(True) == 1 and False in server.speech.voiced
    # A wake is heard with the page's language hint, as a phrase is (#4372).
    assert server.speech.previous == (
        ["EN", "", "", "", "fi", ""] + ["", "fi", "", "", ""] + ["", "", "", ""]
    )
    # The early pass (#4540): only a length a phrase can have reaches the service.
    assert server.speech.early == [0.612, 0.6]
    assert {k: v for k, v in reused.json().items() if k != "ms"} == {
        "reuse": True, "text": "", "language": "fi", "speech_s": None, "segments": []
    }
    assert tail.json()["text"] == "hei maailma" and "reuse" not in tail.json()
    assert refused.json()["text"] == bogus.json()["text"] == "hei maailma"
    early_kept = [
        json.loads(line) for line in (tmp_path / "kept-early/kept.jsonl").read_text().splitlines()
    ]
    assert [(k["id"] if k["id"].startswith("w") else "?", k.get("replaces"))
            for k in early_kept] == [("?", "e2"), ("w3", "e3"), ("w4", "e4"), ("w5", None)]
    reused_kept = [
        json.loads(line)
        for line in (tmp_path / "kept-early/reused.jsonl").read_text().splitlines()
    ]
    assert [(k["early"], k["early_s"], k["source"]) for k in reused_kept] == [
        ("e1", 0.612, "voice")
    ]
    assert (tmp_path / f"kept-early/{reused_kept[0]['id']}.wav").read_bytes() == b"RIFF....R"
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
        assert host.transcribe([], "fi") == {
            "text": "", "language": "fi", "seconds": 0.0, "snr_db": None,
            "speech_s": 0.0, "engine": "parakeet",
        }
        # A phrase with no speech past its early pass's clip reuses its words at once
        # (#4540); speech reaching past it is heard whole.
        reuse = host.transcribe([1], "fi", early_s=0.5)
        assert (reuse["reuse"], reuse["text"], reuse["language"]) == (True, "", "fi")
        silero = []
        module.speech_spans = lambda samples: silero.append(1) or [{"start": 0, "end": 8001}]
        assert host.transcribe([1], "fi", early_s=0.5)["text"] == "Tee siitä commit ja pushaa se."
        # Silero runs once: the tail check's spans serve the noise reading too.
        assert silero == [1]

        def broken_silero(samples):
            raise RuntimeError("Silero failed")

        # A tail check that fails is doubt: the whole phrase is heard.
        module.speech_spans = broken_silero
        assert host.transcribe([1], "fi", early_s=0.5)["text"] == "Tee siitä commit ja pushaa se."
        assert not module.new_speech_after([{"start": 0, "end": 8000}], 0.5)
        later = [{"start": 0, "end": 100}, {"start": 9000, "end": 9600}]
        assert module.new_speech_after(later, 0.5)
        assert [module.early_seconds(v) for v in ("0.5", "", "nan", "-1", "0", "61", "x")] == [
            0.5, None, None, None, None, None, None
        ]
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
    loaded = SimpleNamespace(session="pooled")
    piper = SimpleNamespace(PiperVoice=SimpleNamespace(load=lambda path: loaded))
    with mock.patch.dict(sys.modules, {"onnxruntime": runtime, "piper": piper}):
        assert module.piper_voice("/v/fi.onnx").session == "pool-less"
    assert sessions == [("/v/fi.onnx", False, ["CPUExecutionProvider"])]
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
    # Silero closes speech well inside the page's pause, so the quiet tail is cut.
    script = Path(__file__).resolve().parents[1] / "src/agentdeck/web/static/voice_mode.js"
    pause = int(re.search(r"HOST_PAUSE_MS = (\d+)", script.read_text()).group(1))
    # faster-whisper ends a span where the quiet began, plus the pad (#4901 helpers).
    assert server.module.VAD_SILENCE_MS < pause and server.module.VAD_PAD_MS < pause
    # A one-word answer the page started a phrase for (3 chunks of 4096 samples at
    # 48 kHz, about 255 ms) is never too short for the VAD to keep.
    assert server.module.VAD_MIN_SPEECH_MS < 3 * 4096 * 1000 // 48000
    assert garbled.status_code == 503
    assert (spoken.status_code, spoken.headers["content-type"], spoken.content) == (
        200, "audio/wav", b"RIFF-wav"
    )
    assert server.speech.said == [
        ("Valmis.", "fi", "fi_FI-harri-medium", 1.5),
        ("Done.", "en", "en_US-ryan-high", 1.0),
        ("Hi.", "en", "en_US-joe-medium", 1.0),
    ]
    # The service's own defaults match the setting's, for a request naming no voice.
    assert server.module.DEFAULT_VOICES == {
        "en": SpeechConfig().voice_en, "fi": SpeechConfig().voice_fi
    }
    assert cross.status_code == 403
    assert dead.status_code == 503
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


@shipped("scripts/speech_server.py", "scripts/wake_server.py")
async def test_words_that_go_on_are_heard_with_the_owner_check_except_at_a_kiosk(tmp_path):
    """The deck asks for the owner check (#5126) on every phrase whose words go on,
    🎤, voice mode and an "Alexa" wake with words after it alike, with the mic that
    heard it; never on a kiosk page, which the family talks to, nor on a clip heard
    only to confirm the name."""
    from fastapi import FastAPI

    from agentdeck.config import AppConfig
    from agentdeck.web.routes_speech import router

    app = FastAPI()
    app.include_router(router)
    app.state.config = AppConfig()
    app.state.config.speech.socket = str(tmp_path / "s.sock")
    app.state.config.speech.wake_socket = str(tmp_path / "w.sock")
    app.state.config.speech.wake_log_dir = str(tmp_path / "wake")
    server = _speech_server(tmp_path / "s.sock")
    waker = _wake_server(tmp_path / "w.sock")
    headset = "&mic=" + quote("Bluetooth headset · call")
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
            for url in (
                "/api/speech/transcribe?source=voice" + headset,
                "/api/speech/transcribe?source=dictation&kiosk=1" + headset,
                "/api/speech/transcribe?source=probe",
                "/api/speech/wake?id=o1&word=alexa" + headset,  # words go on
                "/api/speech/wake?id=o2&word=alexa&kiosk=1",
                "/api/speech/wake?id=o3&word=alexa",  # the name alone
            ):
                body = b"RIFF..A" if "o3" in url else b"RIFF..AA"
                assert (await client.post(url, content=body)).status_code == 200
    finally:
        server.shutdown()
        waker.shutdown()
    assert server.speech.owners == [
        (True, "Bluetooth headset · call"), (False, ""), (True, ""),
        (True, "Bluetooth headset · call"), (False, ""), (False, ""),
    ]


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


@shipped("scripts/speech_server.py", "scripts/wake_server.py")
def test_a_streamed_phrase_that_missed_is_scored_again_from_later_starts(tmp_path):
    """#6103: "Hey Jarvis" scores high or low by where in an 80 ms frame it begins."""
    import array
    import sys

    server = _wake_server(tmp_path / "w.sock")
    module = sys.modules[type(server).__module__]

    class Model:
        def reset(self):
            pass

        def predict(self, frame):
            return {"m": sum(sample > 0 for sample in frame) / len(frame)}

    def ends(quiet, seconds=0):
        """The end of a phrase with one frame of sound, ``quiet`` samples into a frame."""
        stream = module.Stream(
            Model(), "m", 0.9, lambda: None, decode=lambda data: array.array("h", data)
        )
        stream.start("p")
        sound = [0] * quiet + [9] * module.FRAME + [0] * (seconds * module.SAMPLE_RATE)
        assert stream.feed(array.array("h", sound).tobytes()) == []
        return stream.end()

    try:
        assert ends(960) == [
            {"crossed": "p", "score": 1.0, "at": 0.16},
            {"end": "p", "score": 1.0, "at": 0.16},
        ]
        assert ends(1120) == [{"end": "p", "score": 0.875, "at": None}]
        # Too long to be scored again before the page stops waiting for the answer.
        assert ends(960, seconds=10) == [{"end": "p", "score": 0.75, "at": None}]
    finally:
        server.shutdown()
        server.server_close()


@shipped("scripts/speech_server.py", "scripts/wake_server.py")
def test_the_waiting_microphone_streams_to_the_detector_and_each_phrase_is_answered_once(
    tmp_path, monkeypatch
):
    """The waiting microphone streamed (#4539): "Hey Jarvis" is told the moment its
    frame crosses, "Alexa" once speech recognition heard the name and by default not
    before, however sure the detector is (#4779); with ``wake_sure`` set, a `sure` to
    beep on before that when the detector scores it 0.99 (#4614), every ended
    phrase gets one ``done``, the wake log one line per phrase however it was
    answered, and a stream the detector refuses tells the page to send clips."""
    import json
    import threading
    from collections import OrderedDict

    from fastapi import FastAPI
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from agentdeck.config import AppConfig
    from agentdeck.web import routes_speech
    from agentdeck.web.routes_speech import router

    # Ids other tests logged in this process (the clip route's "a1") are not ours.
    monkeypatch.setattr(routes_speech, "_logged_ids", OrderedDict())
    app = FastAPI()
    app.include_router(router)
    app.state.config = AppConfig()
    speech = app.state.config.speech
    speech.socket = str(tmp_path / "s.sock")
    speech.wake_socket = str(tmp_path / "w.sock")
    speech.wake = "detector"
    speech.wake_log_dir = str(tmp_path / "wake")
    speech.wake_thresholds = {"alexa": 0.9}
    server = _speech_server(tmp_path / "s.sock")
    waker = _wake_server(tmp_path / "w.sock")
    # 80 ms frames: quiet, and loud (scored 0.95 by the stand-in model).
    quiet, loud = b"\x10\x00" * 1280, b"\x00\x60" * 1280
    very = b"\x00\x7d" * 1280
    # As loud to the detector, but Silero hears no speech in it (#5001).
    noise = b"\x01\x60" * 1280
    # Silero's stand-in hears speech in the loud and very loud frames, and in audio
    # ending in ``T`` as before.
    server.module.speech_spans = lambda data: (
        [{"start": 0, "end": 9}]
        if data.endswith(b"T") or loud[:4] in data or very[:4] in data
        else []
    )

    def say(socket, phrase, *chunks, language=None):
        mark = {"phrase": phrase, "mic": "Pixel\n"}
        if language:
            mark["language"] = language
        socket.send_text(json.dumps(mark))
        for chunk in chunks:
            socket.send_bytes(chunk)
        socket.send_text(json.dumps({"end": phrase}))

    def answers(socket, phrase):
        got = []
        while not got or got[-1].get("done") != phrase:
            got.append(socket.receive_json())
            if "sure" in got[-1]:
                heard.set()
        return got

    # Speech recognition answers at once, but after the `sure` where there is one.
    heard = threading.Event()
    heard.set()
    transcribe = server.speech.transcribe

    def held(*args, **kwargs):
        assert heard.wait(5)
        return transcribe(*args, **kwargs)

    monkeypatch.setattr(server.speech, "transcribe", held)

    try:
        uds = httpx.HTTPTransport(uds=str(tmp_path / "s.sock"))
        with httpx.Client(transport=uds) as direct:
            direct.post("http://speech/transcribe?hint=two%20words", content=b"RIFF")
        with TestClient(app) as client:
            with client.websocket_connect("/api/speech/wake-stream?page=p1") as page:
                page.send_text(json.dumps({"ping": 1}))
                say(page, "j1", quiet * 3, loud, quiet * 10)
                jarvis = answers(page, "j1")
                say(page, "q1", quiet * 5)
                nothing = answers(page, "q1")
                # A name in the last part-frame crosses in the silence scored after it,
                # as a clip's would.
                say(page, "t1", quiet * 2, loud[:1280])
                tail = answers(page, "t1")
                # A near miss is scored again from later starts (#6103): a longer sound
                # is found by one of them, a shorter by none.
                say(page, "s1", quiet * 2, quiet[:1800], loud[:740], quiet * 3)
                again = answers(page, "s1")
                say(page, "s2", quiet * 2, quiet[:2000], loud[:540], quiet * 3)
                missed = answers(page, "s2")
                # Audio outside a phrase is not passed on.
                page.send_bytes(loud)
                # A phrase the page started over without ending gets no answer.
                page.send_text(json.dumps({"phrase": "x1"}))
                page.send_bytes(loud)
                say(page, "q2", quiet)
                started_over = answers(page, "q2")
                # "Hey Jarvis" crossed on sound with no speech in it is not woken
                # (#5001); speech heard by the phrase's end still wakes it.
                say(page, "n1", quiet * 3, noise, quiet * 10)
                silent = answers(page, "n1")
                say(page, "l1", quiet * 3, noise, quiet * 2, loud, quiet * 2)
                late_speech = answers(page, "l1")
            # The page also sent j1 as a clip (its done came late): answered, not
            # logged twice.
            clip = client.post("/api/speech/wake?id=j1", content=b"RIFF..JT")
            with client.websocket_connect("/api/speech/wake-stream?page=p2&word=alexa") as page:
                # Whisper's stand-in hears "Alexa" in audio ending in "A".
                # The language the page heard last goes with each phrase to Whisper.
                say(page, "a1", quiet * 3, loud * 3 + b"AA", language="fi")
                alexa = answers(page, "a1")
                say(page, "a2", quiet * 3, loud * 3)
                refused = answers(page, "a2")
                # By default nothing beeps before Whisper's yes, however sure (#4779).
                say(page, "a0", quiet * 3, very * 3 + b"AA")
                unsure_default = answers(page, "a0")
            speech.wake_sure = {"alexa": 0.99}
            with client.websocket_connect("/api/speech/wake-stream?page=p2&word=alexa") as page:
                # Sure: told on its own frame, whatever speech recognition then says.
                heard.clear()
                say(page, "a3", quiet * 3, loud + very * 2 + b"AA")
                sure_yes = answers(page, "a3")
                heard.clear()
                say(page, "a4", quiet * 3, very * 3)
                sure_no = answers(page, "a4")
            # An "Alexa" nothing confirms wakes at once, heard whole as before (#4788).
            speech.wake_sure, speech.wake_confirm = {}, []
            with client.websocket_connect("/api/speech/wake-stream?page=p2&word=alexa") as page:
                say(page, "a5", quiet * 3, loud * 3)
                unconfirmed = answers(page, "a5")
            speech.wake_confirm = ["alexa"]
            # The same page's next connection replaces its older one at once.
            with client.websocket_connect("/api/speech/wake-stream?page=p3") as old:
                with client.websocket_connect("/api/speech/wake-stream?page=p3") as new:
                    say(new, "r1", quiet)
                    renewed = answers(new, "r1")
                    replaced = old.receive()
            waker.detector.busy = True
            with client.websocket_connect("/api/speech/wake-stream?page=p4") as page:
                busy = page.receive_json()
            waker.detector.busy = False
            speech.wake = "shadow"
            with client.websocket_connect("/api/speech/wake-stream?page=p5") as page:
                shadow = page.receive_json()
            # Another site's page, or one that does not name itself, is refused.
            with pytest.raises(WebSocketDisconnect) as cross:
                with client.websocket_connect(
                    "/api/speech/wake-stream?page=p6", headers={"origin": "https://elsewhere"}
                ):
                    pass
            with pytest.raises(WebSocketDisconnect) as unnamed:
                with client.websocket_connect("/api/speech/wake-stream"):
                    pass
    finally:
        server.shutdown()
        server.server_close()
        waker.shutdown()
        waker.server_close()

    # "Hey Jarvis" is told at once, on the frame it crossed, then once more as done,
    # each saying its phrase is not to be heard as words (#4788), and the first where
    # in the phrase it crossed, to tell a sentence said after it from the name alone
    # (#4804).
    assert jarvis == [
        {"woken": "j1", "score": 0.95, "name_only": True, "at": 0.32},
        {"done": "j1", "woken": True, "score": 0.95, "name_only": True, "at": 0.32},
    ]
    assert silent == [{"done": "n1", "woken": False, "score": 0.95}]
    assert late_speech[-1] == {
        "done": "l1", "woken": True, "score": 0.95, "name_only": True, "at": 0.32
    }
    assert nothing == [{"done": "q1", "woken": False, "score": 0.01}]
    assert tail[-1] == {
        "done": "t1", "woken": True, "score": 0.95, "name_only": True, "at": 0.24
    }
    assert again == [
        {"woken": "s1", "score": 0.95, "name_only": True, "at": 0.32},
        {"done": "s1", "woken": True, "score": 0.95, "name_only": True, "at": 0.32},
    ]
    assert missed == [{"done": "s2", "woken": False, "score": 0.3}]
    assert unconfirmed == [
        {"woken": "a5", "score": 0.95},
        {"done": "a5", "woken": True, "score": 0.95},
    ]
    # x1 may still beep early (the page ignores a phrase it moved past), but it
    # is never done.
    assert [a for a in started_over if "done" in a] == [
        {"done": "q2", "woken": False, "score": 0.01}
    ]
    assert clip.json()["woken"] is True
    # "Alexa": confirming first, woken only on Whisper's yes, then done.
    assert alexa == [
        {"confirming": "a1"},
        {"woken": "a1", "score": 0.95},
        {"done": "a1", "woken": True, "score": 0.95},
    ]
    assert refused == [{"confirming": "a2"}, {"done": "a2", "woken": False, "score": 0.95}]
    assert unsure_default == [
        {"confirming": "a0"},
        {"woken": "a0", "score": 0.995},
        {"done": "a0", "woken": True, "score": 0.995},
    ]
    assert sure_yes == [
        {"confirming": "a3"},
        {"sure": "a3", "score": 0.995},
        {"woken": "a3", "score": 0.95},
        {"done": "a3", "woken": True, "score": 0.995},
    ]
    assert sure_no == [
        {"confirming": "a4"},
        {"sure": "a4", "score": 0.995},
        {"done": "a4", "woken": False, "score": 0.995},
    ]
    assert server.speech.previous[-5:] == ["fi", "", "", "", ""]
    # Each confirm told Whisper the name; a hint that is not one word is not passed on.
    assert server.speech.hints == ["", "Alexa", "Alexa", "Alexa", "Alexa", "Alexa"]
    # A streamed confirm sends no words on, so it is never judged by voice (#5126):
    # a kiosk's ordinary "Alexa" wakes it whoever says it.
    assert server.speech.owners[1:] == [(False, "")] * 5
    assert renewed == [{"done": "r1", "woken": False, "score": 0.01}]
    assert replaced["type"] == "websocket.close"
    assert busy == {"fallback": "detector busy"}
    assert shadow == {"fallback": "no detector"}
    assert cross.value.code == unnamed.value.code == 1008
    # The word's own threshold reached the detector.
    assert waker.detector.streamed[:3] == [
        ("jarvis", 0.5, None), ("alexa", 0.9, None), ("alexa", 0.9, 0.99)
    ]
    log = (tmp_path / "wake/wake-log.jsonl").read_text()
    lines = [json.loads(line) for line in log.splitlines()]
    assert [(x["id"], x["woken"], x.get("confirmed")) for x in lines] == [
        ("j1", True, None), ("q1", False, None), ("t1", True, None),
        ("s1", True, None), ("s2", False, None), ("q2", False, None),
        ("n1", False, None), ("l1", True, None), ("a1", True, True), ("a2", False, False),
        ("a0", True, True),
        ("a3", True, True), ("a4", False, False), ("a5", True, None),
        ("r1", False, None),
    ]
    assert [x["id"] for x in lines if x.get("sure")] == ["a3", "a4"]
    assert lines[0]["stream"] is True and lines[0]["mic"] == "Pixel"
    assert lines[0]["crossed_at"] == 0.32 and lines[0]["seconds"] == 1.12
    assert [x.get("speech") for x in lines[:8]] == [
        True, None, True, True, None, None, False, True,
    ]
    # A wake and a near miss keep their audio; the phrase joins Whisper's log line.
    assert sorted(p.name for p in (tmp_path / "wake").glob("*.wav")) == [
        "a0.wav", "a1.wav", "a2.wav", "a3.wav", "a4.wav", "a5.wav", "j1.wav", "l1.wav",
        "n1.wav", "s1.wav", "s2.wav", "t1.wav",
    ]
    assert routes_speech._recent_audio["j1"].startswith(b"RIFF")


async def test_the_fast_agent_says_what_the_quiet_agent_is_doing(monkeypatch):
    """The chat silent after a send, the fast agent is told the steps the agent took
    since the person last spoke, read from the transcript, and says one sentence on
    them; "SAY:" alone or no steps says nothing (204). It is saved in the voice log
    and remembered for the next phrase (#3799). A last step with no result yet is
    told as still running, and for how long, so it is said to continue (#3806)."""
    import asyncio
    import json as json_
    import re
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from fastapi import FastAPI, HTTPException

    from agentdeck import voice_helper
    from agentdeck.config import AppConfig
    from agentdeck.models import Account, TranscriptEvent
    from agentdeck.web import routes_speech

    started = datetime.now(UTC) - timedelta(seconds=40)
    replies = ["SAY: Running the tests now.", "SAY:"]
    told = []
    lines = asyncio.Queue()

    def write(data):
        told.append(json_.loads(data)["message"]["content"])
        lines.put_nowait(json_.dumps({"type": "result", "result": replies.pop(0)}).encode())

    async def drain():
        return None

    process = SimpleNamespace(returncode=None, stdout=SimpleNamespace(readline=lines.get),
                              stdin=SimpleNamespace(write=write, drain=drain), kill=lambda: None)
    process.wait = drain

    async def start(account, prompt=None):
        return process

    events = [
        TranscriptEvent(seq=1, role="user", text="Old message"),
        TranscriptEvent(seq=2, role="tool", tool_name="Bash", tool_summary="git log"),
        TranscriptEvent(seq=3, role="user", text="Fix the login bug 🎧"),
        TranscriptEvent(seq=4, role="assistant", tool_name="Read", tool_summary="login.py"),
        TranscriptEvent(seq=5, role="tool", text="file contents"),
        TranscriptEvent(seq=6, role="user", text="and the readme", queued=True),
        TranscriptEvent(seq=7, role="tool", tool_name="Grep", subagent="a1"),
        TranscriptEvent(seq=8, role="assistant", text="API error", failed=True),
        TranscriptEvent(seq=9, role="assistant", text="The bug is in the  session check."),
        TranscriptEvent(seq=10, role="assistant", tool_name="Bash", ts=started,
                        tool_display_name="Run tests", tool_summary="pytest -q " + "x" * 200),
    ]
    transcript = SimpleNamespace(events=events)

    async def load_transcript(account, session):
        return transcript

    provider = SimpleNamespace(load_transcript=load_transcript)
    resolved = []

    def resolve(request, key):
        if key.endswith(":gone"):
            raise HTTPException(status_code=404, detail="no such chat")
        resolved.append(key)
        return None, None, provider

    monkeypatch.setattr(routes_speech, "resolve_current_leg", resolve)
    monkeypatch.setattr(voice_helper, "start_process", start)
    app = FastAPI()
    app.include_router(routes_speech.router)
    app.state.config = AppConfig()
    app.state.accounts = [Account("claude_code:main", "claude_code", "main", Path("/a/main"))]
    app.state.app_state = SimpleNamespace(usage={}, sessions={})
    key = "claude_code:main:quiet"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
        said = await client.post("/api/voice/narrate", json={
            "session_key": key, "seconds": 5, "lang": "fi", "run": "r", "id": "n1"})
        # The page then says which line it really spoke.
        spoke = await client.post("/api/voice/sent", json={
            "session_key": key, "id": "n1", "spoken": "Running the tests now."})
        # On the side chat (#4349): its steps, told to the main chat's fast agent.
        nothing = await client.post("/api/voice/narrate", json={
            "session_key": key, "seconds": 30, "transcript_key": "claude_code:main:side"})
        gone = await client.post("/api/voice/narrate", json={
            "session_key": key, "transcript_key": "claude_code:main:gone"})
        transcript.events = events[:3]
        no_steps = await client.post("/api/voice/narrate", json={"session_key": key})
        no_key = await client.post("/api/voice/narrate", json={})
    agent = voice_helper._agents[key]
    await voice_helper.end(key)

    assert said.status_code == 200 and said.json() == {"say": "Running the tests now."}
    assert spoke.status_code == 204
    assert [nothing.status_code, no_steps.status_code, no_key.status_code] == [204, 204, 400]
    assert gone.status_code == 204
    assert resolved[:2] == [key, "claude_code:main:side"]
    assert "claude_code:main:side" not in voice_helper._agents
    # The last call has no result yet: it is marked running, with how long (#3806).
    assert re.fullmatch(
        "Agent working quietly for 5 seconds. What it did since the person last spoke:\n"
        "- Read: login.py\n- Wrote: The bug is in the session check.\n"
        f"- Run tests: pytest -q {'x' * 138}… \\(still running for 4\\d seconds, "
        "no result yet\\)\n\nSay it in Finnish.", told[0])
    # A result after it, whichever parallel call it answers, means it may be done.
    then = started + timedelta(seconds=40)
    result = TranscriptEvent(seq=11, role="tool", text="ok")
    call = TranscriptEvent(seq=12, role="assistant", tool_name="Bash", ts=started)
    assert voice_helper.steps(events + [result], then)[-1].endswith("…")
    assert voice_helper.steps([call, result, call], then)[-1] == (
        "Bash (still running for 40 seconds, no result yet)")
    assert voice_helper.steps([call, call, result], then) == ["Bash", "Bash"]
    assert "edelleen" in voice_helper.system_prompt()
    assert told[1].startswith("Agent working quietly for 30 seconds.")
    assert told[1].endswith("Say it in the language of their last message.")
    assert len(told) == 2
    assert agent.history == ["You, while it worked: Running the tests now."]
    saved = voice_helper.saved([key])
    assert [(p["say"], p["quiet"], p["outcome"]) for p in reversed(saved)] == [
        ("Running the tests now.", 5, "answered"), ("", 30, "answered")]
    assert saved[-1]["narrated"][0] == "Read: login.py"
    assert saved[-1]["spoken"] == "Running the tests now." and saved[0]["spoken"] is None


async def test_the_fast_agent_answers_at_once_and_relays_what_was_meant(monkeypatch):
    """Each phrase goes to one Haiku process per chat, kept open between phrases: its
    SAY line is spoken, its RELAY line is sent, NONE sends nothing, and a rewording is
    not trusted. Its memory is only what was said by voice; a process that misses the
    timeout is closed, and a fresh one is told the voice conversation so far. Voice
    mode turning off ends it; another site cannot use it (#3444). Every phrase is
    saved and read back on the chat's voice log page, timeouts included (#3475).
    The page can start it before a phrase; its instructions carry the owner's words,
    the deck's projects and the chat's title; a filler "Okay," is not spoken (#3507)."""
    import asyncio
    import json as json_
    from types import SimpleNamespace

    from fastapi import FastAPI

    from agentdeck import voice_helper
    from agentdeck.config import AppConfig
    from agentdeck.models import Account
    from agentdeck.web.routes_speech import router

    class FakeProcess:
        def __init__(self, replies):
            self.replies, self.told, self.returncode = list(replies), [], None
            self.lines = asyncio.Queue()
            self.stdin = SimpleNamespace(write=self.write, drain=self.drain)
            self.stdout = SimpleNamespace(readline=self.lines.get)

        def write(self, data):
            self.told.append(json_.loads(data)["message"]["content"])
            reply = self.replies.pop(0)
            if reply is not None:  # None: it never answers
                self.lines.put_nowait(b'{"type": "assistant"}\n')
                self.lines.put_nowait(json_.dumps({"type": "result", "result": reply}).encode())

        async def drain(self):
            return None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    started = []
    scripts = [
        ["SAY: Starting on the login bug.\nRELAY: Fix the login bug.",
         "SAY: Okay.\nRELAY: NONE",
         "SAY: Sure.\nRELAY: Rewrite the whole app in Rust and deploy it to every server.",
         None],
        ["SAY: Adding a test.\nRELAY: and add a test for it"],
        ["SAY: Okay, the greeting.\nRELAY: Hello."],
    ]

    async def start(account, prompt=None):
        started.append(account.key)
        prompts.append(prompt)
        process = FakeProcess(scripts[len(started) - 1])
        processes.append(process)
        return process

    processes, prompts = [], []
    monkeypatch.setattr(voice_helper, "start_process", start)
    monkeypatch.setattr(voice_helper, "TURN_TIMEOUT_S", 0.05)
    app = FastAPI()
    app.include_router(router)
    app.state.config = AppConfig()
    main = Account("claude_code:main", "claude_code", "main", Path("/accounts/main"))
    app.state.accounts = [main]
    chat = SimpleNamespace(
        project=SimpleNamespace(authoritative=True), project_name="bazaar",
        display_title="Fix the login bug")
    app.state.app_state = SimpleNamespace(usage={}, sessions={"claude_code:main:s1": chat})
    app.state.config = AppConfig()
    transport = httpx.ASGITransport(app=app)

    async def hear(text, aloud=(), key="claude_code:main:s1"):
        return await client.post("/api/voice/heard", json={
            "session_key": key, "text": text, "aloud": list(aloud), "id": text[:8]})

    async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
        warmed = await client.post("/api/voice/warm", json={"session_key": "claude_code:main:s1"})
        warm_again = await client.post(
            "/api/voice/warm", json={"session_key": "claude_code:main:s1"})
        first = await hear("Fix the log in bag.")
        # The page says what it really sent, here with words typed meanwhile (#3475).
        reported = await client.post("/api/voice/sent", json={
            "session_key": "claude_code:main:s1", "id": "Fix the ",
            "text": "Fix the login bug. please", "how": "sent"})
        noise = await hear("Thanks for watching.", aloud=["On it, reading the logs."])
        reworded = await hear("Check the logs.")
        missed = await hear("And add a test four it.")
        fresh = await hear("and add a test four it")
        cross = await client.post("/api/voice/heard", json={
            "session_key": "k", "text": "hi"}, headers={"sec-fetch-site": "cross-site"})
        empty = await hear(" ")
        ended = await client.post(
            "/api/voice/end", json={"session_key": "claude_code:main:s1", "run": "r1"})
        after_end = dict(voice_helper._agents)
        # A warm sent before the end but delivered after it starts nothing.
        late_warm = await client.post(
            "/api/voice/warm", json={"session_key": "claude_code:main:s1", "run": "r1"})
        late_phrase = await client.post("/api/voice/heard", json={
            "session_key": "claude_code:main:s1", "text": "Hello.", "run": "r1"})
        after_late_warm = (dict(voice_helper._agents), len(started))
        # A chat whose page went away without saying so is closed once idle,
        # with no later phrase to notice it.
        monkeypatch.setattr(voice_helper, "IDLE_S", 0.01)
        # An owner who always speaks Finnish is always acknowledged in Finnish (#3525).
        app.state.config.speech.language = "fi"
        await hear("Hello.", key="claude_code:main:s2")
        await asyncio.sleep(0.05)
        after_idle = dict(voice_helper._agents)
        app.state.accounts = []
        none = await hear("Hello.")

    saved = voice_helper.saved(["claude_code:main:s1"])
    assert [(p["heard"], p["outcome"], p["relay"]) for p in reversed(saved)] == [
        ("Fix the log in bag.", "answered", "Fix the login bug."),
        ("Thanks for watching.", "answered", None),
        ("Check the logs.", "answered", "Check the logs."),
        ("And add a test four it.", "timed out", "And add a test four it."),
        ("and add a test four it", "answered", "and add a test for it"),
        ("Hello.", "no account", "Hello."),
    ]
    assert saved[-2]["aloud"] == ["On it, reading the logs."] and saved[1]["fresh"]
    assert reported.status_code == 204
    assert saved[-1]["report"]["sent"] == "Fix the login bug. please"
    assert saved[-2]["report"] is None
    assert saved[3]["reply"].startswith("SAY: Sure.\nRELAY: Rewrite the whole app")

    assert first.json() == {"say": "Starting on the login bug.", "relay": "Fix the login bug."}
    # Started ahead by the page, once: the first phrase found it running.
    assert warmed.status_code == warm_again.status_code == 204
    assert not saved[-1]["fresh"]
    assert "AgentDeck" in prompts[0] and ", bazaar." in prompts[0]
    assert prompts[0].endswith("titled: Fix the login bug")
    assert "acknowledgement, in the language they spoke" in prompts[0]
    assert "acknowledgement, in Finnish" in prompts[2]
    assert noise.json() == {"say": "", "relay": None}
    assert "rescued" not in saved[-2]
    assert reworded.json() == {"say": "Sure.", "relay": "Check the logs."}
    assert missed.status_code == 503
    assert fresh.json() == {"say": "Adding a test.", "relay": "and add a test for it"}
    # One process per chat, kept open; a second only after the first missed its turn.
    assert started == ["claude_code:main"] * 3
    assert processes[0].returncode == -9
    assert processes[0].told[0] == "Heard: Fix the log in bag."
    assert processes[0].told[1] == (
        "Said aloud by the agent since:\nOn it, reading the logs.\n\nHeard: Thanks for watching.")
    # The fresh process is told the voice conversation, and nothing else: the
    # phrase the timed-out one never answered too, which the next one follows on.
    assert processes[1].told == ["Earlier in this voice conversation:\n"
        "Person: Fix the log in bag.\nYou: Starting on the login bug.\n"
        "Agent said aloud: On it, reading the logs.\nPerson: Thanks for watching.\n"
        "Person: Check the logs.\nYou: Sure.\nPerson: And add a test four it.\n\n"
        "Heard: and add a test four it"]
    assert ended.status_code == 204 and after_end == {}
    assert late_warm.status_code == 204 and after_late_warm == ({}, 2)
    assert late_phrase.status_code == 503
    assert processes[1].returncode == -9
    assert after_idle == {} and processes[2].returncode == -9
    assert [r.status_code for r in (cross, empty, none)] == [403, 400, 503]
    # Voice mode ending while a process is still starting: it is closed, not left
    # running untracked (#3448 review).
    gate = asyncio.Event()
    late = FakeProcess(["SAY: Hi.\nRELAY: hi"])

    async def slow_start(account, prompt=None):
        await gate.wait()
        return late

    monkeypatch.setattr(voice_helper, "start_process", slow_start)
    app.state.accounts = [main]
    turn = asyncio.create_task(voice_helper.heard(app, "s3", "hi", []))
    await asyncio.sleep(0)
    await voice_helper.end("s3")
    gate.set()
    raced = await turn
    assert raced is None and late.returncode == -9 and "s3" not in voice_helper._agents
    parse = voice_helper.parse
    assert parse("SAY: (no reply)\nRELAY: NONE", "thanks for watching") == (
        voice_helper.Answer("", None))
    assert parse("SAY: Okay.\nRELAY: NONE.", "None.").relay == "None."
    assert parse("Starting now.", "fix it") == voice_helper.Answer("", "fix it")
    assert parse("SAY: Okay, the login bug.\nRELAY: fix it", "fix it").say == "The login bug."
    assert parse("SAY: OK.\nRELAY: fix it", "fix it").say == "OK."
    assert parse("SAY: Okayish.\nRELAY: fix it", "fix it").say == "Okayish."
    # A short yes or no is never dropped as noise; a lone "you" after a question is
    # the Finnish "juu", elsewhere it goes as heard; "uh-huh" and real noise still are
    # dropped (#3521).
    assert parse("SAY:\nRELAY: NONE", "Joo.") == voice_helper.Answer("", "Joo.")
    assert parse("SAY:\nRELAY: NONE", "Ei, ei.").relay == "Ei, ei."
    assert parse("SAY:\nRELAY: NONE", "You.", question=True).relay == "Juu."
    assert parse("SAY: Yes.\nRELAY: You.", "You.", question=True).relay == "Juu."
    assert parse("SAY:\nRELAY: NONE", "You.").relay == "You."
    assert parse("SAY:\nRELAY: NONE", "Uh-huh.", question=True).relay is None
    assert parse("SAY:\nRELAY: NONE", "Bröt.", question=True).relay is None
    assert parse("SAY: Sure.\nRELAY: thank you", "Thank you", question=True).relay == (
        "thank you")
    # Words Whisper doubted reach the chat as heard, marked, however the fast agent
    # reworded them, and are never noise (#3817).
    doubted = "Tee se. [unsure: Igu su aseto sorriva.]"
    assert parse("SAY: Ok.\nRELAY: Tee se. Eli sun asetus jää.", doubted).relay == doubted
    kept = "SAY: Ok.\nRELAY: Tee se nyt. [unsure: Igu su aseto sorriva.]"
    assert parse(kept, doubted).relay == "Tee se nyt. [unsure: Igu su aseto sorriva.]"
    assert parse("SAY:\nRELAY: NONE", "[unsure: No.]").relay == "[unsure: No.]"
    assert parse("SAY:\nRELAY: NONE", doubted).relay == doubted
    # Nor is a doubted lone "you" a sure "Juu.", or a doubted phrase a jump (#3817).
    assert parse("SAY:\nRELAY: Juu.", "[unsure: You.]", question=True).relay == (
        "[unsure: You.]")
    assert parse("BACK", "[unsure: Back to deck.]", back=True) == voice_helper.Answer(
        "", "[unsure: Back to deck.]")
    # Words that stop mid-thought are marked MORE, so the page waits for the rest
    # (#3934): on any reply, doubted words too; never on noise or a jump.
    unfinished = "SAY: Kolme, selvä.\nRELAY: Meillä on kolme vaihtoehtoa.\nMORE."
    assert parse(unfinished, "Meillä on kolme vaihtoehtoa.") == voice_helper.Answer(
        "Kolme, selvä.", "Meillä on kolme vaihtoehtoa.", more=True)
    assert parse(unfinished, "Ja sitten [unsure: min]").more
    assert not parse("SAY:\nRELAY: NONE\nMORE", "Bröt.").more
    assert not parse("BACK\nMORE", "back to the deck chat", back=True).more
    # A phrase called noise that holds a request or a question goes as heard (#4542),
    # unless it is mostly the agent's own last lines heard back.
    noise = "SAY:\nRELAY: NONE"
    lost = "Katsotaan mitkä vörkit tarvitsevat minua nyt."
    assert parse(noise, lost) == voice_helper.Answer("", lost, rescued=True)
    for real in ("Kuinkahan saisin testit ajettua nopeammin?", "Voitko katsoa?",
                 "Onkohan se valmis", "Tehdään iso muutos.", "Näytä lokit.",
                 "Could you check it", "What now", "Jarvis, avaa kalenteri",
                 "Did you look at Build 3.0?", "Mennään.", "Tullaan takaisin",
                 "Is it ready?", "So what now", "Minkä takia", "Let's fix the bug",
                 "Miten poistan tekstin 'thanks for watching'?",
                 "Can we remove the subscribe button?",
                 "Please remove the subscribe button.", "Thanks for watching. What now?",
                 "Subscribe to my channel. Is it ready?", "Thanks for watching, what now?",
                 "Subscribe to my channel, is it ready?", "Please subscribe me to the newsletter",
                 "Thanks for watching, what now? Please subscribe.",
                 "Don't forget to subscribe, what now?"):
        assert parse(noise, real).relay == real, real
    for junk in ("Pop.", "Mm-hmm.", "Alexa!", "Hey Jarvis.", "Jako on kaksi.",
                 "Thanks for watching.", "Let's go.", "Nähdään.",
                 "Please subscribe to my channel.", "Alexa, thanks for watching",
                 "Like and subscribe.", "Please like and subscribe.",
                 "Please, subscribe to my channel.", "Thank you for watching, please subscribe.",
                 "Please like, comment and subscribe.", "Please like, share and subscribe.",
                 "Please, like, share and subscribe.", "Please don't forget to subscribe.",
                 "Hey Jarvis. Thanks for watching."):
        assert parse(noise, junk).relay is None, junk
    # An apostrophe inside a word ends no clause; a quote mark does.
    for said in ("Don't say 'watching'", "Don’t say ‘watching’"):
        assert voice_helper._CLAUSE_END.split(said)[0::2] == [said[:10], "watching", ""]
    said = ["Joo.", "Netin tuokset eivät antaneet selvää vastausta, katsotaan uudestaan."]
    heard_back = "Netin tuokset eivät antaneet selvää vastausta, katsotaan."
    assert parse(noise, heard_back, said=said).relay is None
    assert parse(noise, heard_back, said=said[:1]).relay == heard_back
    # Only the last four lines said aloud count, and a short reply is never an echo.
    assert parse(noise, heard_back, said=said + ["a", "b", "c", "d"]).relay == heard_back
    assert parse(noise, "Tehdään se.", said=["Tehdään se."]).relay == "Tehdään se."
    assert parse(noise + "\nMORE", "Katsotaan sitten").more
    assert not parse("SAY: Ok.\nRELAY: Tee se.", "Tee se.").more
    agent = voice_helper._Agent("q")
    assert voice_helper._asked(agent, ["Long line " * 80 + "Shall I?"])
    agent.history = ["Agent said aloud: Which one?", "Person: hm"]
    assert voice_helper._asked(agent, []) and not voice_helper._asked(agent, ["Done."])
    command = voice_helper.fast_command("/bin/claude")
    assert "[unsure: …]" in command[command.index("--system-prompt") + 1]
    assert command[:4] == ["/bin/claude", "-p", "--model", "haiku"]
    assert command[command.index("--input-format") + 1] == "stream-json"
    assert "--no-session-persistence" in command and "Never add, guess" in command[
        command.index("--system-prompt") + 1]
    assert "go back to the deck chat" not in prompts[0]

    # The way back to the deck chat (#3816): told only in a chat that is not the deck chat
    # while one exists, it sends nothing and names the deck chat's page. A BACK from a
    # process not told it is only words.
    assert parse("BACK", "back to the deck chat", back=True) == voice_helper.Answer(
        "", None, back=True)
    assert parse("BACK", "back to the deck chat").relay == "back to the deck chat"
    app.state.db = SimpleNamespace(deck_chat_starts=lambda: [("deck-token", "first", 0)])
    app.state.app_state = SimpleNamespace(
        usage={}, sessions={"claude_code:main:s1": chat},
        session_key_for_token={"deck-token": "claude_code:main:deck"}.get,
        chat_identity_key=lambda key: key, chat_path_for_session=lambda key: f"/chats/{key}")
    monkeypatch.setattr(voice_helper, "start_process", start)
    # This part tests no timeout, so both are loosened far past any slow run: the short
    # ones above would close the deck chat's agent between phrases and start one no
    # script is left for (#4914).
    monkeypatch.setattr(voice_helper, "IDLE_S", 600)
    monkeypatch.setattr(voice_helper, "TURN_TIMEOUT_S", 60)
    scripts.extend([["BACK"], ["BACK", "SAY: Kolme.\nRELAY: Kolme vaihtoehtoa.\nMORE",
                               "SAY:\nRELAY: NONE", "SAY:\nRELAY: NONE",
                               "SAY:\nRELAY: NONE", "SAY:\nRELAY: NONE"]])
    spoke = "Avaan nyt kalenterin, katsotaan mitä siellä on."
    async with httpx.AsyncClient(transport=transport, base_url="http://deck") as client:
        back = await hear("Take me back to the deck chat.")
        stays = await hear("Back.", key="claude_code:main:deck")
        more = await hear("Kolme vaihtoehtoa.", key="claude_code:main:deck")
        # Called noise, a real request goes as heard; the agent's own line heard back
        # a phrase later, known only from the history, does not (#4542).
        rescued = await hear(
            "Katsotaan mitkä vörkit tarvitsevat minua.", [spoke], key="claude_code:main:deck")
        echoed = await hear(spoke, key="claude_code:main:deck")
        # The fast agent's own line heard back is an echo once the page said it; a
        # line it only proposed and never spoke is no echo.
        narration = "Ajetaan testit uudestaan ja katsotaan tulos nyt."
        voice_helper._agents["claude_code:main:deck"].history.append(
            voice_helper.NARRATED_HEAD + narration)
        unspoken = await hear(narration, key="claude_code:main:deck")
        await client.post("/api/voice/sent", json={
            "session_key": "claude_code:main:deck", "id": "n1", "spoken": narration})
        narrated = await hear(narration, key="claude_code:main:deck")
    assert "go back to the deck chat" in prompts[-2] and "BACK" in prompts[-2]
    assert "go back to the deck chat" not in prompts[-1]
    assert back.json() == {"say": "", "relay": None, "jump": {
        "path": "/chats/claude_code:main:deck", "title": "Deck chat"}}
    assert stays.json()["relay"] == "Back."
    assert more.json() == {"say": "Kolme.", "relay": "Kolme vaihtoehtoa.", "more": True}
    assert rescued.json() == {"say": "", "relay": "Katsotaan mitkä vörkit tarvitsevat minua."}
    assert echoed.json() == narrated.json() == {"say": "", "relay": None}
    assert unspoken.json()["relay"] == narration
    deck_log = voice_helper.saved(["claude_code:main:deck"])
    assert deck_log[4]["more"] is True
    assert deck_log[3]["rescued"] is True and "rescued" not in deck_log[2]
    assert voice_helper.saved(["claude_code:main:s1"])[0]["back"] is True


async def test_an_answer_thrown_away_is_forgotten_and_the_waits_are_saved(monkeypatch):
    """#3765: the page asks the fast agent as soon as a phrase's words come back and
    throws the answer away when more words join; the next ask names it, so its lines
    leave the history and the process is told it was never spoken. The page's
    measured waits are saved with the phrase, with the chat's own two parts read from
    its transcript (#4360). The "Mm." is gone (#3780): nothing reads one and its route
    is no more."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from fastapi import FastAPI

    from agentdeck import voice_helper
    from agentdeck.config import AppConfig
    from agentdeck.models import Account, TranscriptEvent
    from agentdeck.web import routes_speech

    told, starts = [], []

    class Process:
        returncode = None

        def __init__(self):
            self.lines = asyncio.Queue()
            self.stdin = SimpleNamespace(write=self.write, drain=self.drain)
            self.stdout = SimpleNamespace(readline=self.lines.get)

        def write(self, data):
            told.append(json.loads(data)["message"]["content"])
            result = {"type": "result", "result": f"SAY: Heard {len(told)}.\nRELAY: x"}
            self.lines.put_nowait(json.dumps(result).encode())

        async def drain(self):
            return None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def start(account, prompt=None):
        starts.append(prompt)
        return Process()

    monkeypatch.setattr(voice_helper, "start_process", start)
    app = FastAPI()
    app.include_router(routes_speech.router)
    app.state.config = AppConfig()
    app.state.accounts = [Account("claude_code:main", "claude_code", "main", Path("/a"))]
    app.state.app_state = SimpleNamespace(usage={}, sessions={})
    forwarded = []

    async def forward(request, path, **kwargs):
        forwarded.append((path, kwargs["json"]))
        return SimpleNamespace(content=b"RIFFmm")

    monkeypatch.setattr(routes_speech, "_forward", forward)
    key = "claude_code:main:s9"
    # The chat's transcript: the message the page sent lands 3 s after the deck had the
    # send (a Claude process started cold), and the first words 2.5 s after that, after
    # a tool call and past an earlier message the same words start.
    sent_at = []

    def stamp(seconds):
        return datetime.fromtimestamp(sent_at[0] + seconds, UTC)

    class Provider:
        async def load_transcript(self, account, session):
            return SimpleNamespace(events=[
                TranscriptEvent(seq=1, role="user", text="Fix the login bug", ts=stamp(-60)),
                TranscriptEvent(seq=2, role="assistant", text="Old.", ts=stamp(-59)),
                TranscriptEvent(seq=3, role="user", text="Fix the login bug\n\n(Voice mode…)",
                                ts=stamp(3)),
                TranscriptEvent(seq=4, role="assistant", tool_name="Bash", ts=stamp(4)),
                TranscriptEvent(seq=5, role="assistant", text="🔊 Fixed.", ts=stamp(5.5)),
            ])

    legs = []

    def leg(request, key):
        legs.append(key)
        return None, None, Provider()

    monkeypatch.setattr(routes_speech, "resolve_current_leg", leg)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://deck"
    ) as client:

        async def hear(text, phrase_id, drop="", aloud=()):
            return await client.post("/api/voice/heard", json={
                "session_key": key, "text": text, "id": phrase_id, "drop": drop,
                "aloud": list(aloud)})

        await hear("Fix the", "p1", aloud=["Done."])
        await hear("Fix the login bug", "p2", drop="p1", aloud=["Done."])
        # Its lines read aloud, sent again, count once for the echo guard (#4542).
        assert voice_helper._agents[key].voiced == ["Done."]
        # A drop naming an ask that is not the last one changes nothing.
        await hear("And the test", "p3", drop="p1")
        await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p2", "text": "Fix the login bug", "how": "sent"})
        sent_at.append(voice_helper.sent_reports(key, "p2")[-1]["at"])
        # Saved once its answer reaches the page, and again with the voice; every wait
        # either measured is kept, in whichever order they land (#4360 review).
        await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p2",
            "timing": {"words": 210, "sent": 1210, "pressed": 2300, "shown": 8200}})
        timing = await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p2",
            "timing": {"words": 210, "stt": 150, "sent": 1210, "pressed": 2300, "shown": 8200,
                       "voice": 9030.4, "bogus": 1, "sent_x": -1, "agent": 5, "early": "tail",
                       "draft": True}})
        # A way the page does not name is not kept (#4540).
        await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p3", "timing": {"words": 300, "early": "<b>"}})
        listed = await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p3",
            "timing": {"words": 300, "early": ["early"], "draft": "yes"}})
        # The answer-on-the-page report landing after the voiced one loses no voice.
        await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p2",
            "timing": {"words": 210, "sent": 1210, "pressed": 2300, "shown": 8200}})
        # A phrase never reported as sent keeps the page's own waits alone.
        await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p3", "timing": {"words": 300, "voice": 4000}})
        # A phrase sent to the side chat (#4349) is timed from that chat's transcript.
        await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p4", "text": "Fix the login bug", "how": "sent",
            "to": "claude_code:main:side"})
        await client.post("/api/voice/sent", json={
            "session_key": key, "id": "p4", "timing": {"words": 300, "voice": 4000}})
        mm = await client.get("/api/voice/filler?language=fi")

    # Six spoken sentences reach the fast agent whole (#4115).
    long_line = "It ran again and passed. " * 40
    assert voice_helper._clip(long_line, voice_helper.MAX_ALOUD_CHARS) == long_line.strip()

    agent = voice_helper._agents[key]
    assert told[0] == "Said aloud by the agent since:\nDone.\n\nHeard: Fix the"
    assert told[1] == (voice_helper.UNSPOKEN + "\n\nSaid aloud by the agent since:\nDone."
                       "\n\nHeard: Fix the login bug")
    assert told[2] == "Heard: And the test"
    assert agent.history == ["Agent said aloud: Done.", "Person: Fix the login bug",
                             "You: Heard 2.", "Person: And the test", "You: Heard 3."]
    # A fresh process is given the history, which never held the dropped ask.
    agent.last_id, agent.last_lines, agent.new = "p3", 2, True
    agent.history.pop()
    agent.history.pop()
    assert voice_helper.message("x", [], agent.history) == (
        "Earlier in this voice conversation:\nAgent said aloud: Done.\n"
        "Person: Fix the login bug\nYou: Heard 2.\n\nHeard: x")
    saved = voice_helper.saved([key])
    assert [p.get("replaces") for p in saved] == [None, "p1", None]
    assert timing.status_code == listed.status_code == 204
    assert saved[1]["timing"] == {"words": 210, "stt": 150, "sent": 1210, "pressed": 2300,
                                  "shown": 8200, "voice": 9030, "agent": 3000, "answer": 2500,
                                  "early": "tail", "draft": True}
    assert saved[0]["timing"] == {"words": 300, "voice": 4000} and len(starts) == 1
    assert legs == [key, key, key, "claude_code:main:side"]
    assert voice_helper.sent_reports(key, "p4")[-1]["to"] == "claude_code:main:side"
    assert "to" not in voice_helper.sent_reports(key, "p2")[-1]
    # Other transcript shapes (#4360): the message not in it yet, in it with no
    # answer yet (a failed line or a subagent's is no answer), and a blank send.
    later = [TranscriptEvent(seq=1, role="user", text_parts=("Check the logs",), ts=stamp(1)),
             TranscriptEvent(seq=2, role="assistant", text="x", subagent="a1", ts=stamp(2)),
             TranscriptEvent(seq=3, role="assistant", text="API error", failed=True,
                             ts=stamp(3))]
    def waited(events, *sends):
        """Each send (seconds after the first, its words) timed from ``events``."""
        reports = [{"at": sent_at[0] + at, "sent_for": f"s{i}", "sent": text}
                   for i, (at, text) in enumerate(sends)]
        return [{k: round(v) for k, v in voice_helper.host_waits(events, reports, f"s{i}")
                 .items()} for i in range(len(sends))]

    assert waited(later, (0, "Something else")) == [{}]
    assert waited(later, (0, "Check  the\nlogs")) == [{"agent": 1000}]
    assert waited(later, (10, "Check the logs")) == [{}]
    assert waited(later, (0, "  ")) == [{}]
    assert voice_helper.host_waits(later, [], "s0") == {}
    # The same question twice inside the clock slack (#4360 review): each send takes
    # its own line in order, and the first answer, which came before the second Send,
    # is never the second's. Until the second line shows, the second has none.
    twice = [TranscriptEvent(seq=1, role="user", text="Is the oven on", ts=stamp(1.5)),
             TranscriptEvent(seq=2, role="assistant", text="Yes.", ts=stamp(2)),
             TranscriptEvent(seq=3, role="user", text="Is the oven on", ts=stamp(3.2)),
             TranscriptEvent(seq=4, role="assistant", text="Still yes.", ts=stamp(4))]
    sends = ((0, "Is the oven on"), (2.5, "Is the oven on"))
    assert waited(twice, *sends) == [{"agent": 1500, "answer": 500},
                                     {"agent": 700, "answer": 800}]
    assert waited(twice[:2], *sends) == [{"agent": 1500, "answer": 500}, {}]
    # Both sent before either line came: still one line each, in order.
    assert waited(twice, (0, "Is the oven on"), (0.2, "Is the oven on")) == [
        {"agent": 1500, "answer": 500}, {"agent": 3000, "answer": 800}]
    # A first send whose line never came takes none beyond its window.
    assert waited(twice, (-200, "Is the oven on"), (0, "Is the oven on"))[1] == {
        "agent": 1500, "answer": 500}
    # Queued behind a busy turn: the enqueue is not the agent taking it, nor the busy
    # turn's words its answer. The later line with its words is (#4360 review).
    queued = [TranscriptEvent(seq=1, role="user", text="Check the logs", queued=True,
                              ts=stamp(0.5)),
              TranscriptEvent(seq=2, role="assistant", text="Old turn.", ts=stamp(2)),
              TranscriptEvent(seq=3, role="user", text="Check the logs", ts=stamp(4)),
              TranscriptEvent(seq=4, role="assistant", text="Looking.", ts=stamp(5))]
    assert waited(queued[:2], (0, "Check the logs")) == [{}]
    assert waited(queued, (0, "Check the logs")) == [{"agent": 4000, "answer": 1000}]
    # Its queued copy and the line taking it in are both its own: a second identical
    # send takes neither.
    assert waited(queued, (0, "Check the logs"), (0.2, "Check the logs"))[1] == {}
    # Two identical phrases both queued behind a busy turn (#4360 review): neither is
    # taken until its own delivery shows, and the deliveries go to them in order.
    both = [TranscriptEvent(seq=1, role="user", text="Check the logs", queued=True,
                            ts=stamp(0.5)),
            TranscriptEvent(seq=2, role="user", text="Check the logs", queued=True,
                            ts=stamp(0.7)),
            TranscriptEvent(seq=3, role="assistant", text="Old turn.", ts=stamp(2)),
            TranscriptEvent(seq=4, role="user", text="Check the logs", ts=stamp(4)),
            TranscriptEvent(seq=5, role="assistant", text="Looking.", ts=stamp(5)),
            TranscriptEvent(seq=6, role="user", text="Check the logs", ts=stamp(7)),
            TranscriptEvent(seq=7, role="assistant", text="Again.", ts=stamp(7.5))]
    pair = ((0, "Check the logs"), (0.2, "Check the logs"))
    assert waited(both[:3], *pair) == [{}, {}]
    assert waited(both[:5], *pair) == [{"agent": 4000, "answer": 1000}, {}]
    assert waited(both, *pair) == [{"agent": 4000, "answer": 1000},
                                   {"agent": 6800, "answer": 500}]
    # Shown part by part on the voice log, and summed up over the recent phrases.
    assert voice_helper.timing_parts(saved[1]["timing"]) == [
        ("Speech to words", 210), ("of which speech model", 150), ("Wait for more words", 1000),
        ("Fast helper", 1090), ("Agent takes it", 3000), ("Agent answers", 2500),
        ("Answer to the page", 400), ("Voice made", 830), ("Total", 9030),
        ("Total to the page", 8200)]
    summary = {row["label"]: row for row in voice_helper.timing_summary(saved)}
    assert summary["Total"] == {"label": "Total", "median": 6515, "slowest": 9030, "count": 2}
    assert summary["Total to the page"]["count"] == 1
    # An answer never read aloud (🎤 alone, or cut off) is timed to the page, and counts.
    unread = {"words": 200, "sent": 1200, "pressed": 2000, "shown": 5000}
    assert voice_helper.timing_parts(unread)[-1] == ("Total to the page", 5000)
    summary = {row["label"]: row for row in voice_helper.timing_summary(
        [{"timing": unread}, *saved])}
    assert summary["Total to the page"] == {
        "label": "Total to the page", "median": 6600, "slowest": 8200, "count": 2}
    assert summary["Total"]["count"] == 2 and summary["Fast helper"]["count"] == 2
    assert summary["Agent takes it"]["count"] == 1
    assert mm.status_code in (404, 405) and forwarded == []


async def test_a_reply_held_on_purpose_keeps_why_and_its_voice_stays_out_of_the_summary(
    tmp_path, monkeypatch
):
    """#4543: voice mode held a reply it could have read as it was written."""
    from agentdeck import voice_helper

    monkeypatch.setattr(voice_helper, "LOG_DIR", tmp_path)
    await voice_helper.timed("k", "p1", {"shown": 900, "voice": 1500, "waited": "talking"})
    await voice_helper.timed("k", "p2", {"shown": 800, "voice": 1000, "waited": "because"})
    lines = [json.loads(line) for line in voice_helper.log_path("k").read_text().splitlines()]
    assert [line["timing"] for line in lines] == [
        {"shown": 900, "voice": 1500, "waited": "talking"},
        {"shown": 800, "voice": 1000},
    ]
    summary = voice_helper.timing_summary([{"timing": t["timing"]} for t in lines])
    # The hold lengthened only its voice: the way to the page still counts.
    counts = {row["label"]: row["count"] for row in summary}
    assert counts["Total"] == counts["Voice made"] == 1
    assert counts["Total to the page"] == 2


@pytest.mark.browser
async def test_speech_adds_to_the_draft_never_sends_and_stops_on_send(tmp_path):
    """The button adds no height and a crowded phone row still fits, words land after
    the draft as they are heard, typing mid-dictation moves the anchor, a send aborts
    listening so nothing refills the cleared box, an error says why, Android's growing
    repeats are not doubled, and the language is Finnish until switched."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    from agentdeck.models import IssueRef

    app = _web_app(tmp_path, max_message_chars=500)
    # The issue chip and a price are what crowded the row on a real phone.
    app.state.app_state.set_issues("codex:test:sid", [IssueRef("eerovil/agentdeck", 2456)])
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 320, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        sent = []

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-speech-button]")
        await mic.wait_for(state="visible")

        layout = await page.evaluate(
            """() => {
              const form = document.querySelector('form.inject-form');
              const control = form.querySelector('.speech-control');
              const withMic = form.getBoundingClientRect().height;
              control.style.display = 'none';
              const without = form.getBoundingClientRect().height;
              control.style.display = '';
              const send = form.querySelector('#composer-controls button[type=submit]');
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
                // 🎤, ⚡ and the issue chip; 🎧 needs the speech service (#3470).
                chipsWhole: chips.length === 3 && chips.every(c => c.width >= 29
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
                       pressed: document.querySelector('form.inject-form [data-speech-button]')
                         .getAttribute('aria-pressed'),
                       status: document.querySelector('form.inject-form .speech-status')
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
                       pressed: document.querySelector('form.inject-form [data-speech-button]')
                         .getAttribute('aria-pressed') })"""
        )

        # A send while listening aborts, and a late result cannot refill the box.
        await mic.click()
        await page.evaluate("__speech.emit([[' now', false]])")
        async with page.expect_response("**/inject"):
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
            """() => { const s = document.querySelector('form.inject-form .speech-status');
                       const b = document.querySelector('form.inject-form [data-speech-button]');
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
        await page.locator("form.inject-form [data-speech-lang-cycle]").click()
        switched = await page.evaluate(
            """() => ({ recognizers: __speech.made.length, previous: __speech.made.at(-2).calls,
                       lang: __speech.last().lang, calls: __speech.last().calls,
                       pressed: document.querySelector('form.inject-form [data-speech-button]')
                         .getAttribute('aria-pressed'),
                       status: document.querySelector('form.inject-form .speech-status')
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
        await bare_page.wait_for_selector("form.inject-form #inject-message")
        bare_visible = await bare_page.locator(
            "form.inject-form [data-speech-button]").is_visible()

        # With the speech service 🎧 joins the row, and the crowded row still fits.
        app.state.templates.env.globals["host_speech"] = True
        hosted = await browser.new_context(viewport={"width": 320, "height": 780},
                                           service_workers="block")
        await hosted.add_init_script(_NO_RECOGNITION)
        await hosted.add_init_script(_FAKE_MICROPHONE)
        hosted_page = await hosted.new_page()
        await hosted_page.goto(f"{base_url}/sessions/codex:test:sid")
        await hosted_page.locator("form.inject-form [data-voice-button]").wait_for(
            state="visible")
        crowded = await hosted_page.evaluate(
            """() => {
              const form = document.querySelector('form.inject-form');
              const edge = form.getBoundingClientRect().right;
              const chips = [...form.querySelectorAll(
                '.composer-actions > .speech-control, .composer-actions > details')]
                .map(el => el.getBoundingClientRect());
              const send = form.querySelector('#composer-controls button[type=submit]');
              return {
                chips: chips.filter(c => c.width >= 29 && c.right <= edge).length,
                sendOnScreen: send.getBoundingClientRect().right <= window.innerWidth,
                overflow: document.documentElement.scrollWidth >
                  document.documentElement.clientWidth,
              };
            }"""
        )
        # The microphone's border says what voice mode is doing, with the marks
        # voice_mode.js sets: idle none, on, then waiting for its name (#6121).
        borders = await hosted_page.evaluate("""() => {
            const mic = document.querySelector('.inject-form [data-voice-mic]');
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
    assert crowded == {"chips": 4, "sendOnScreen": True, "overflow": False}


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

    app = _web_app(tmp_path, max_message_chars=500)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-speech-button]")
        await mic.wait_for(state="visible")
        box = page.locator("#inject-message")
        state = """() => ({
          value: document.getElementById('inject-message').value,
          calls: __speech.last().calls.slice(), made: __speech.made.length,
          pressed: document.querySelector('form.inject-form [data-speech-button]')
            .getAttribute('aria-pressed'),
          status: document.querySelector('form.inject-form .speech-status').hidden
            ? '' : document.querySelector('form.inject-form .speech-status').textContent })"""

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

    app = _web_app(tmp_path, max_message_chars=500)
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
        mic = page.locator("form.inject-form [data-speech-button]")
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

    app = _web_app(tmp_path, max_message_chars=500)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-speech-button]")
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

    app = _web_app(tmp_path, max_message_chars=500)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_FAKE_RECOGNITION)
        page = await context.new_page()
        await page.clock.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-speech-button]")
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
        await page.evaluate("document.querySelector('form.inject-form').requestSubmit()")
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


# Speech out for voice mode: `window.__voice.spoken` collects every utterance, and
# each one ends at once so the flow moves on.
_FAKE_SYNTHESIS = """
(() => {
  const spoken = [];
  class FakeUtterance { constructor(text) { this.text = text; } }
  window.SpeechSynthesisUtterance = FakeUtterance;
  Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: {
    speak(u) {
      // A browser that will not speak here never starts the utterance, or fails it.
      if (window.__voice.mute) return;
      if (window.__voice.refuse) {
        setTimeout(() => u.onerror({ error: 'not-allowed' }), 0);
        return;
      }
      spoken.push(u.text);
      u.onstart && u.onstart();
      if (window.__voice.hold) held.push(u); else setTimeout(() => u.onend && u.onend(), 0);
    },
    cancel() { held.length = 0; }, getVoices() { return []; },
  } });
  const held = [];
  window.__voice = { spoken, hold: false, held, mute: false, refuse: false };
})();
"""

# A turn as the live stream swaps it in: the status fragment, then the reply.
_TURN = """
(([state, reply]) => {
  if (reply) {
    const transcript = document.querySelector('.transcript');
    const row = document.createElement('div');
    row.id = 'event-' + Math.random().toString(36).slice(2);
    row.className = 'ev assistant';
    row.innerHTML = '<div class="ev-text"></div>';
    // Raw markdown, or HTML as the page's markdown pass leaves it.
    const text = row.querySelector('.ev-text');
    if (/<br>/.test(reply)) text.innerHTML = reply; else text.textContent = reply;
    transcript.appendChild(row);
    transcript.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
  }
  // The stream re-sends the composer's controls on every turn change: Stop while working.
  document.getElementById('composer-controls').innerHTML = (state === 'thinking'
    ? '<button class="stop-button" type="submit" form="interrupt-form">Stop</button>' : '')
    + '<button type="submit">Send</button>';
  // 'background': still thinking, but only on work the ended turn left running (#3529).
  const tag = state === 'background'
    ? '<span class="status-tag thinking" data-background>thinking</span>'
    : `<span class="status-tag ${state}">${state}</span>`;
  const status = document.getElementById('session-status');
  status.innerHTML = `<div class="session-head">${tag}</div>`;
  status.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
})
"""

# Rows landing in the transcript in one swap: a tool call, or a message as the deck
# renders one it delivered ('user:<its action ID>', or 'user:' for one sent elsewhere).
_ROW = """
((kinds) => {
  const transcript = document.querySelector('.transcript');
  [].concat(kinds).forEach((kind) => {
    const row = document.createElement('div');
    const user = kind.startsWith('user:');
    row.className = user ? 'ev user' : 'ev tool tool-call';
    if (user) row.id = 'event-' + Math.random().toString(36).slice(2);
    if (user && kind.length > 5) row.dataset.observedActionId = kind.slice(5);
    row.innerHTML = '<div class="ev-text">' + (user ? 'message 🎧' : 'tool') + '</div>';
    transcript.appendChild(row);
  });
  transcript.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
})
"""

# A deck message as the deck renders one it delivered: a folded notice, not `.ev.user`;
# `queued` while it waits behind the running turn.
_DECK_ROW = """
((queued) => {
  const transcript = document.querySelector('.transcript');
  const row = document.createElement('details');
  row.id = 'event-' + Math.random().toString(36).slice(2);
  row.className = 'ev deck-notice';
  if (queued) row.dataset.queued = '';
  row.innerHTML = '<summary>Merged #12</summary>';
  transcript.appendChild(row);
  transcript.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
})
"""


# How long the chat may stay quiet before the fast agent speaks (#3799), as "<after a
# send> <while it works>" in seconds.
_QUIET = """
((seconds) => document.querySelector('form.inject-form .voice-control')
  .setAttribute('data-voice-quiet-seconds', seconds))
"""


def _action_id(body):
    """The action ID a sent form carried, urlencoded or multipart."""
    import re

    return re.search(r'client_action_id"?(?:=|\r\n\r\n)([0-9a-f-]{36})', body).group(1)


class _HostVoice:
    """The deck's speech service for voice mode, faked at its two routes. `said` is
    every text read aloud, as asked for; `hear(text)` speaks into the fake microphone
    (`_FAKE_MICROPHONE`), and the host transcribes that phrase as `text`. A phrase
    with nothing queued is heard as no words. `hold` reads for 20 s (or that many
    seconds), and `hang`
    never answers a reading, as a browser that will not play in the background.
    `wait`, an event, holds each transcription until it is set. A phrase in `doubted`
    comes back as wholly unsure (#3817). A text holding a piece in `held` reads for
    20 s alone, so a reading can be stopped in its second sentence (#5139)."""

    def __init__(self, page):
        self.page = page
        self.said, self.phrases, self.queue, self.hung = [], [], [], []
        self.bodies = []
        self.languages, self.narrated, self.doubted = [], [], set()
        self.narration = ""
        self.hold = self.hang = False
        self.held = set()
        self.wait = None
        self.other_voice = False

    async def install(self):
        await self.page.route("**/api/speech/say", self._say)
        await self.page.route("**/api/speech/transcribe*", self._transcribe)
        await self.page.route("**/api/voice/narrate", self._narrate)

    async def _narrate(self, route):
        # The fast agent on the chat's quiet work (#3799): `narration` is its line,
        # empty for nothing to say.
        self.narrated.append(json.loads(route.request.post_data))
        if not self.narration:
            await route.fulfill(status=204)
            return
        await route.fulfill(status=200, content_type="application/json",
                            body=json.dumps({"say": self.narration}))

    async def _say(self, route):
        body = json.loads(route.request.post_data)
        self.said.append(body["text"])
        self.languages.append(body["language"])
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
        parts = [{"text": text, "unsure": text in self.doubted}]
        await route.fulfill(status=200, content_type="application/json",
                            body=json.dumps({"text": text, "language": "en", "segments": parts,
                                             "other_voice": self.other_voice}))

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

    app = _web_app(tmp_path, **kwargs)
    app.state.templates.env.globals["host_speech"] = True
    return app


_VOICE_STATE = ("() => document.querySelector('[data-voice-button]')"
                ".getAttribute('data-voice-state')")
_LISTENING = f"() => ({_VOICE_STATE})() === 'listening'"
# Voice mode's bubble as a JS expression: its text, or null while it is hidden, so a
# shown empty bubble does not pass for no bubble (#4355).
_BUBBLE = ("(s => s.hidden ? null : s.textContent)("
           "document.querySelector('.voice-control .speech-status'))")
# The chat composer's 🎤 is voice mode's microphone with a speech service (#3787):
# with voice_mode.js kept off the page, it dictates as on the forms that still do.
_VOICE_MODE_JS = "**/static/voice_mode.js*"


# Someone who taps 🎤 each time it goes back to waiting for the name in After replies, so
# it listens on as these tests need.
_TAPS_ON = """(() => { if (window.__tapsOn) return; window.__tapsOn = setInterval(() => {
    const mic = document.querySelector('form.inject-form [data-voice-mic]');
    const kept = JSON.parse(sessionStorage.getItem('agentdeck.voiceCarry') || 'null');
    const button = document.querySelector('form.inject-form [data-voice-button]');
    const menu = document.querySelector('[data-voice-mic-menu]');
    if (mic && kept && kept.hears && kept.room === false && menu.hidden &&
        button.getAttribute('data-voice-state') === 'waiting') mic.click();
  }, 30); })()"""


async def _voice_on(page):
    """Voice mode reading aloud (🎧), with 🎤 in After replies and tapped each time it
    waits for the name (#5628)."""
    await page.locator("form.inject-form [data-voice-button]").click()
    await _listen_on(page)


async def _listen_on(page):
    await _pick(page, "after")
    await page.add_init_script(_TAPS_ON)
    await page.evaluate(_TAPS_ON)


async def _pick(page, mode):
    """🎤's long-press menu (#3787): 'jarvis', 'after' (After replies) or 'off'."""
    item = page.locator(f'form.inject-form [data-voice-mic-mode="{mode}"]')
    # A page still settling (the desktop list mounting beside the chat) can swap the
    # composer under the first press.
    for _ in range(3):
        await _hold(page, page.locator("form.inject-form [data-voice-mic]"))
        if await item.is_visible():
            break
    await item.click()


async def _hold(page, locator):
    """A long press on 🎤: it opens the menu of how it listens (#3787). Held until the menu
    is open, not for a fixed time: a busy page can see the release before its own 600 ms are
    up (#6360). Without a menu in 10 s it lets go, and the caller finds none."""
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    box = await locator.bounding_box()
    await page.mouse.move(box["x"] + 5, box["y"] + 5)
    await page.mouse.down()
    with contextlib.suppress(PlaywrightTimeoutError):
        await page.locator("[data-voice-mic-menu]:not([hidden])").first.wait_for(timeout=10000)
    await page.mouse.up()


_SERVICE_WORKER_ASKED = """
  window.__updates = 0;
  Object.defineProperty(navigator.serviceWorker, 'controller', {
    configurable: true, get: () => ({scriptURL: '/sw.js'})
  });
  navigator.serviceWorker.register = () => Promise.resolve({
    update: () => { window.__updates += 1; return Promise.resolve(); }
  });
"""


_POCKET = "!!document.querySelector('[data-pocket-screen]')"


async def _slide(page, share):
    """Drags pocket mode's knob `share` of the way along its track, one finger."""
    knob = await page.locator("[data-pocket-knob]").bounding_box()
    track = await page.locator("[data-pocket-track]").bounding_box()
    x, y = knob["x"] + knob["width"] / 2, knob["y"] + knob["height"] / 2
    await page.mouse.move(x, y)
    await page.mouse.down()
    await page.mouse.move(x + (track["width"] - knob["width"]) * share, y, steps=8)
    await page.mouse.up()


@pytest.mark.browser
async def test_voice_mode_says_again_it_is_on_when_its_stream_reopens(tmp_path):
    """A web restart forgets which chats have voice mode on, so wake-ons lost their voice
    line until the next phrase (#5009): the page warms again each time its event stream
    opens while voice mode is on, once for streams opening together, and not while off."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        warmed = []

        async def warm(route):
            warmed.append(json.loads(route.request.post_data))
            await route.fulfill(status=204)

        await page.route("**/api/voice/warm", warm)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        reopen = "document.body.dispatchEvent(new CustomEvent('htmx:sseOpen', {bubbles: true}))"
        await page.evaluate(reopen)
        await page.wait_for_timeout(200)
        assert warmed == []  # voice mode off: nothing to say
        await _voice_on(page)
        await wait_until(page, "listening", _LISTENING)
        before = len(warmed)
        # Every stream on the page reopens after a restart: one warm for them all.
        await page.evaluate(f"{reopen}; {reopen}; {reopen}")
        for _ in range(50):
            if len(warmed) > before:
                break
            await page.wait_for_timeout(100)
        await page.wait_for_timeout(300)
        assert len(warmed) == before + 1 and warmed[-1]["session_key"] == "codex:test:sid"
        await browser.close()


@pytest.mark.browser
async def test_pocket_mode_blacks_the_screen_and_ignores_touches_while_voice_goes_on(tmp_path):
    """Pocket mode (#4792): 🌙 shows only while voice mode is on and lays a black screen
    over the page. Taps on the buttons under it, Back and a short slide do nothing;
    voice mode still hears and sends. A first touch only shows the slider; a slide all
    the way leaves pocket mode with voice mode still on."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        sent, errors = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        pocket = page.locator("form.inject-form [data-pocket-button]")
        voice = page.locator("form.inject-form [data-voice-button]")
        await voice.wait_for(state="visible")
        assert not await pocket.is_visible()
        await _voice_on(page)
        await wait_until(page, "listening", _LISTENING)
        await pocket.click()
        assert await page.evaluate(_POCKET)
        assert await page.evaluate(
            "getComputedStyle(document.querySelector('[data-pocket-screen]')).backgroundColor"
        ) == "rgb(0, 0, 0)"
        assert await page.locator("[data-pocket-hint]").is_hidden()
        url = page.url

        # A tap where 🎧 sits lands on the black screen: voice mode stays on.
        box = await voice.bounding_box()
        await page.mouse.click(box["x"] + 5, box["y"] + 5)
        assert await voice.get_attribute("aria-pressed") == "true"
        assert await page.locator("[data-pocket-hint]").is_visible()
        assert "voice still on" in await page.locator("[data-pocket-hint]").inner_text()
        # Back stays in pocket mode, on the same chat.
        await page.evaluate("history.back()")
        await page.wait_for_timeout(300)
        assert await page.evaluate(_POCKET) and page.url == url
        # A slide stopped half way leaves it on.
        await _slide(page, 0.5)
        assert await page.evaluate(_POCKET)

        # Voice mode goes on under it: words heard are sent.
        await wait_until(page, "listening in the pocket", _LISTENING)
        await host.hear("add a test for it")
        for _ in range(60):
            if sent:
                break
            await page.wait_for_timeout(50)
        assert "add a test for it" in sent[0]
        # A deploy's reload waits while it is on.
        assert await page.evaluate("window.AgentDeckVoiceHoldsReload()")

        # A slide that starts on the knob while the slider is hidden does nothing.
        hidden_box = await page.evaluate(
            "(() => { const h = document.querySelector('[data-pocket-hint]');"
            " h.hidden = false; const r = document.querySelector('[data-pocket-knob]')"
            ".getBoundingClientRect(); h.hidden = true; return [r.x + 5, r.y + 5]; })()"
        )
        await page.mouse.move(*hidden_box)
        await page.mouse.down()
        await page.mouse.move(hidden_box[0] + 400, hidden_box[1], steps=8)
        await page.mouse.up()
        assert await page.evaluate(_POCKET)

        # Voice mode ending by itself leaves the screen up, says so, and still holds a
        # deploy's reload.
        await page.evaluate("document.documentElement.classList.remove('voice-on')")
        await page.mouse.click(5, 300)
        assert "voice is off" in await page.locator("[data-pocket-hint]").inner_text()
        assert await page.evaluate(_POCKET)
        await page.evaluate("document.documentElement.classList.add('voice-on')")

        # All the way: out, on the same chat, voice mode still on.
        await _slide(page, 1.0)
        assert not await page.evaluate(_POCKET)
        # Its own history entry goes with it, the chat's own left as it was.
        await wait_until(page, "back on the chat's entry",
                         "() => !history.state.agentdeckPocket"
                         " && history.state.agentdeckMobileLayer === 'chat'")
        assert page.url == url
        assert await voice.get_attribute("aria-pressed") == "true"
        assert await page.evaluate("document.documentElement.classList.contains('voice-on')")

        # Unlocked before the browser grants fullscreen (#4793 review): once it does,
        # the chat leaves fullscreen again.
        await page.evaluate("""() => {
          window.__exits = 0;
          document.exitFullscreen = () => { window.__exits += 1; return Promise.resolve(); };
          Object.defineProperty(document, 'fullscreenElement',
            {configurable: true, get: () => window.__full ? document.documentElement : null});
          document.documentElement.requestFullscreen = () =>
            new Promise(done => { window.__grant = () => { window.__full = true; done(); }; });
        }""")
        await pocket.click()
        assert await page.evaluate(_POCKET)
        await page.mouse.click(5, 300)
        await _slide(page, 1.0)
        assert not await page.evaluate(_POCKET)
        await page.evaluate("window.__grant()")
        await wait_until(page, "fullscreen left", "() => window.__exits === 1")
        assert not errors
        await browser.close()


@pytest.mark.browser
async def test_an_open_page_asks_for_a_deploy_and_voice_mode_holds_its_reload(tmp_path):
    """A page left open asks for a new service worker when shown again and when a live
    stream opens again (#4645). Its reload waits mid-sentence and while nobody is at
    the page, but not just after a touch, nor where voice mode survives a reload."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path)
    held = "window.AgentDeckVoiceHoldsReload()"
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(
            playwright, base_url, scripts=(_SERVICE_WORKER_ASKED,)
        )
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await wait_until(page, "the load's check", "() => window.__updates > 0")
        for event in ("new Event('visibilitychange')",
                      "new CustomEvent('htmx:sseOpen')"):
            await page.wait_for_timeout(2100)
            before = await page.evaluate("window.__updates")
            await page.evaluate(f"document.dispatchEvent({event})")
            assert await page.evaluate("window.__updates") == before + 1
            # Several streams opening together ask once.
            await page.evaluate("document.dispatchEvent(new CustomEvent('htmx:sseOpen'))")
            assert await page.evaluate("window.__updates") == before + 1

        assert not await page.evaluate(held)
        await _voice_on(page)
        await wait_until(page, "listening", _LISTENING)
        assert not await page.evaluate(held)
        await page.evaluate("(() => { const now = Date.now.bind(Date);"
                            " Date.now = () => now() + 31000; })()")
        assert await page.evaluate(held)
        # A kiosk's voice mode stays on for good, so only a sentence holds it there.
        await page.evaluate("document.body.setAttribute('data-kiosk', 'room')")
        assert not await page.evaluate(held)
        await page.evaluate("document.body.removeAttribute('data-kiosk')")
        # The reload that helps a page gone dead is not held; a deploy's is.
        assert not await page.evaluate("window.AgentDeckWorkInProgress()")
        claimed = "navigator.serviceWorker.dispatchEvent(new Event('controllerchange'))"
        await page.evaluate(f"window.__old = true; {claimed}")
        await page.wait_for_timeout(1000)
        assert await page.evaluate("window.__old")
        # A touch of the page: the held reload goes ahead at its next 5 s try.
        await page.mouse.click(2, 300)
        await wait_until(page, "reloaded", "() => !window.__old", timeout=15000)
        await page.locator("form.inject-form [data-voice-button]").wait_for()
        await wait_until(page, "carried on", _LISTENING, timeout=15000)

        # It went on with no touch, so the next deploy waits for nobody.
        survives = "localStorage.getItem('agentdeck:voice-survives-reload')"
        assert await page.evaluate(survives) == "1"
        assert not await page.evaluate(held)
        # The wake phrase being said holds it all the same.
        await _pick(page, "jarvis")
        await wait_until(page, "waiting", f"() => ({_VOICE_STATE})() === 'waiting'")
        assert not await page.evaluate(held)
        await page.evaluate("__mic.level(0.5)")
        await wait_until(page, "held mid-phrase", f"() => {held}")
        await page.evaluate("__mic.level(0)")
        await wait_until(page, "free after it", f"() => !{held}", timeout=10000)
        # A page where sound was refused waits for a touch again.
        await page.evaluate(survives.replace("getItem(", "setItem(").replace(")", ", '0')"))
        await page.evaluate("(() => { const now = Date.now.bind(Date);"
                            " Date.now = () => now() + 31000; })()")
        assert await page.evaluate(held)
        await browser.close()
    await app.state.injector.stop()


@pytest.mark.browser
async def test_voice_mode_speaks_the_marked_paragraph_and_sends_what_it_hears(tmp_path):
    """Turned on, it says so and listens; a finished turn's 🔊 paragraph is read and
    nothing else; a second of silence after the words sends them with the
    instruction line; "cancel" sends nothing; mid-turn "stop" presses Stop and other
    words go as a follow-up; a reply with no 🔊 paragraph is read without its code."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    from agentdeck.voice_mode import SHORT_ANSWER_LINE, UNHEARD_LINE, VOICE_LINE

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url, scripts=(_TONES,))
        said = host.said
        sent, stops = [], []
        # A script error, such as a call to a removed helper (#3780), fails the test.
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def stop(route):
            stops.append(route.request.url)
            await route.fulfill(status=202, body='<div id="inject-result"></div>',
                                content_type="text/html")

        async def sends(count):
            for _ in range(60):
                if len(sent) >= count:
                    return
                await page.wait_for_timeout(50)

        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.route("**/sessions/codex:test:sid/interrupt", stop)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        await button.wait_for(state="visible")
        mic = page.locator("form.inject-form [data-voice-mic]")
        # The fast agent speaking for a quiet chat (#3799) is tested on its own below.
        await page.evaluate(_QUIET + "('60 600')")
        # Turned on during a turn it did not see start, which counts as unheard (#3520).
        await page.evaluate(_TURN + "(['thinking', null])")
        await _voice_on(page)
        await wait_until(page, "it listens after saying it is on", _LISTENING)
        started = [said[:], await button.get_attribute("aria-pressed")]
        # The page's own stream can swap the status back meanwhile; the turn is still
        # one this page did not start.
        await page.evaluate(_TURN + "(['thinking', null])")

        # Words heard, then silence: the composer's own Send carries them and the line.
        await host.hear("add a test for it")
        await sends(1)
        # "cancel" alone sends nothing.
        await wait_until(page, "it listens after the acknowledgement", _LISTENING)
        # The send went through without moving the caret into the box, which would
        # open a phone's keyboard over the page (#4354).
        assert await page.evaluate("document.activeElement.name") != "message"
        # Each command is waited on, not a fixed time: the host is asked 0.3 s into the
        # pause (#3765), so its send lands later after `hear` returns than it used to,
        # and the next phrase starting first would join it ("cancel stop").
        tones_cancel = await page.evaluate("__tones.length")
        await host.hear("cancel")
        await wait_until(page, "cancel is done", """() => document.querySelector(
            'form.inject-form .voice-control .speech-status').textContent
            .startsWith('Cancelled')""")
        after_cancel = len(sent)
        # A command gets its own tone, never the "heard" beep first (#4901).
        cancel_tones = await page.evaluate(f"__tones.slice({tones_cancel})")

        # The agent works: "stop" presses Stop, other words go as a follow-up.
        await page.evaluate(_TURN + "(['thinking', null])")
        await host.hear("stop")
        await _until(page, "stop pressed Stop", lambda: bool(stops))
        await host.hear("also check the docs")
        await sends(2)

        # The agent's first 🔊 note is read while it works; a second one is not.
        await wait_until(page, "it listens after the acknowledgement", _LISTENING)
        said_before = len(said)
        await page.evaluate(_TURN + "(['thinking', '🔊 On it, checking the logs.'])")
        await _until(page, "the note was read", lambda: len(said) > said_before)
        await page.evaluate(_TURN + "(['thinking', '🔊 Still going.'])")
        # A note said midway is followed by the work it announced (#4543).
        await page.evaluate(_ROW + "('tool')")
        await page.wait_for_timeout(300)
        noted = said[said_before:]
        await wait_until(page, "it listens after the note", _LISTENING)

        # The turn ends with a marked reply: only its 🔊 paragraph is read. Words still
        # being said when the turn ends are not cut off: they wait for their own
        # silence, and the reply waits for them. They go with the unheard warning, which
        # asks the agent to say again what it said, so that reply is never read; the
        # next turn's is (#3771).
        said_before = len(said)
        sent_before = len(sent)
        host.queue.append("and the changelog")
        await page.evaluate("__mic.level(0.5)")
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(400)
        await page.evaluate("__mic.level(0)")
        await page.wait_for_timeout(600)
        early = len(sent) - sent_before
        # The reply lands 2 s after the status, inside the 4 s window.
        await page.wait_for_timeout(1000)
        await page.evaluate(_TURN + "(['idle', '🔊 Said while they spoke.'])")
        await sends(sent_before + 1)
        await page.wait_for_timeout(600)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(
            _TURN + """(['idle', '<pre><code>🔊 rm -rf build</code></pre>'
                         + '🔊 Done. The `auth` test passes.<br><br>Details: see src/app.py.'])"""
        )
        await _until(page, "the reply was read",
                     lambda: "The test passes." in said[said_before:])
        marked = said[said_before:]

        # A reply without one is read from its first prose paragraph, never its code.
        await wait_until(page, "it listens after the reply", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        said_before = len(said)
        await page.evaluate(
            _TURN + """(['idle', 'Fixed it in https://x.test/a, /var/app.py and src/parser.py'
                         + ' with <code>parse_all()</code> and/or a retry. '
                         + 'It ran again and passed. '.repeat(12)
                         + 'Those were the last words.<br><br>'
                         + '<pre><code>rm -rf build</code></pre>'])"""
        )
        # Read a sentence at a time (#3480): the host is asked for the next one only
        # once the one before is ready, so the first alone is not the whole reading.
        await _until(page, "the unmarked reply was read to its end",
                     lambda: "More on screen." in said[said_before:])
        unmarked = " ".join(said[said_before:])

        # A short turn whose marked reply lands before the status leaves "thinking"
        # is read once, as it lands, and not skipped or repeated at the turn's end.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens during the short turn", _LISTENING)
        said_before = len(said)
        await page.evaluate(_TURN + "(['thinking', '🔊 All green.<br><br>Details below.'])")
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(4500)
        short_turn = said[said_before:]

        # A turn so short the page never sees it start: the reply to a message sent
        # from here is still read, not skipped for "Hey Jarvis" (#3506).
        await wait_until(page, "it listens before the unseen turn", _LISTENING)
        await host.hear("how much would it cost")
        await sends(4)
        await wait_until(page, "it listens after the acknowledgement", _LISTENING)
        said_before = len(said)
        await page.evaluate(_TURN + "(['idle', '🔊 About fifty euros.'])")
        await _until(page, "the unseen turn's reply was read",
                     lambda: "About fifty euros." in said[said_before:])
        unseen_turn = said[said_before:]

        # A turn this page did not start (a wake): what is said during it tells the
        # agent the person had not heard it, naming the last 🔊 line read (#3520).
        await wait_until(page, "it listens before the woken turn", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        await host.hear("yes do it")
        await sends(5)
        await wait_until(page, "it listens after the acknowledgement", _LISTENING)
        await page.evaluate(_TURN + "(['idle', '🔊 Woken turn done.'])")
        await _until(page, "the woken turn's reply was read",
                     lambda: "Woken turn done." in said)

        # A turn that ends with a helper agent still running in the background: the
        # chat stays "thinking", but its reply is read now, not held as mid-turn text
        # until the agent finishes (#3529).
        await wait_until(page, "it listens before the background turn", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        said_before = len(said)
        await page.evaluate(_TURN + "(['background', 'The phone agent is on it.'])")
        await _until(page, "the reply was read while the agent runs",
                     lambda: "The phone agent is on it." in said[said_before:])
        background_turn = said[said_before:]
        await page.evaluate(_TURN + "(['idle', null])")

        # The turn's end reaches the page before its reply (#4543): the reply, with
        # nothing after it, is read as it lands rather than 1.2 s later; a line said
        # midway, with a tool call after it, is not taken for that reply.
        await wait_until(page, "it listens before the status-first turn", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['thinking', 'Midway words.'])")
        await page.evaluate(_ROW + "('tool')")
        said_before = len(said)
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(300)
        landed = time.monotonic()
        await page.evaluate(_TURN + "(['idle', 'The status came first.'])")
        await _until(page, "the reply after the status was read",
                     lambda: "The status came first." in said[said_before:])
        status_first = (said[said_before:], time.monotonic() - landed)

        # Replies that land while one is read (#5228): two deck messages wake the chat
        # while its reply is read. No reply cuts off the one being read, and each is read
        # in order, the deck's rows between them and a re-rendered transcript included.
        await wait_until(page, "it listens before the crowded turns", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        said_before = len(said)
        host.hold = 1.5
        await page.evaluate(_TURN + "(['idle', '🔊 First of three.'])")
        await _until(page, "the first reply is being read",
                     lambda: "First of three." in said[said_before:])
        for reply in ("Second of three.", "Third of three."):
            await page.evaluate(_DECK_ROW)
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + f"(['idle', '🔊 {reply}'])")
        # The stream re-renders the transcript: the same rows as new elements.
        await page.evaluate("(t => { t.innerHTML = t.innerHTML; })"
                            "(document.querySelector('.transcript'))")
        await _until(page, "the crowded replies were read",
                     lambda: "Third of three." in said[said_before:], timeout_ms=15000)
        host.hold = False
        crowded = said[said_before:]

        # A reply landing while one is read, then a deck message starting a turn whose
        # note streams in as a draft: the ended turn's reply is read before that note,
        # never skipped by it, and the running turn's end is read last.
        await wait_until(page, "it listens before the note turn", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        said_before = len(said)
        host.hold = 1.5
        await page.evaluate(_TURN + "(['idle', '🔊 Reply A.'])")
        await _until(page, "reply A is being read", lambda: "Reply A." in said[said_before:])
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 Reply B.'])")
        await page.evaluate(_DECK_ROW)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_DRAFT + "({message_id: 'c1', text: '🔊 Note of C.'})")
        await page.evaluate(_LINE + "(['c1', '🔊 Note of C.'])")
        await _until(page, "the note was read", lambda: "Note of C." in said[said_before:],
                     timeout_ms=15000)
        host.hold = False
        await page.evaluate(_TURN + "(['idle', '🔊 C is done.'])")
        await _until(page, "the running turn's end was read",
                     lambda: "C is done." in said[said_before:])
        noted_after = said[said_before:]

        # A deck message only queued behind the running turn ends no turn: the line
        # before it is not read as a final reply, and the turn's real end is.
        await wait_until(page, "it listens before the queued turn", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        said_before = len(said)
        await page.evaluate(_TURN + "(['thinking', 'Looking at the logs.'])")
        await page.evaluate(_DECK_ROW + "(true)")
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.wait_for_timeout(1200)
        await page.evaluate(_TURN + "(['idle', '🔊 The real end.'])")
        await _until(page, "the queued turn's end was read",
                     lambda: "The real end." in said[said_before:])
        queued_turn = said[said_before:]

        # Nothing is said at a send but its tone (#3799): the chat says it in its own
        # words. Only when it stays quiet while it works does the fast agent speak, here
        # 0.5 s after a send and then every 1.5 s, saying what the agent does; with
        # nothing from it, its own line for the phrase or "Got it, working on it.".
        await page.evaluate(_QUIET + "('0.5 1.5')")
        # The voice log is told which of the fast agent's lines were really said.
        spoken = []

        async def spoken_route(route):
            body = json.loads(route.request.post_data)
            if "spoken" in body:
                spoken.append(body["spoken"])
            await route.fulfill(status=204)

        async def tests_too(route):
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"say": "The tests, got it.", "relay": "check the tests too"}))

        await page.route("**/api/voice/sent", spoken_route)
        await wait_until(page, "it listens before the message", _LISTENING)
        said_before = len(said)
        await host.hear("look at the logs")
        await page.wait_for_timeout(1500)
        idle_send = said[said_before:]
        await wait_until(page, "it listens before the second message", _LISTENING)
        said_before = len(said)
        await page.route("**/api/voice/heard", tests_too)
        await host.hear("check the tests too")
        await sends(len(sent) + 1)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['thinking', '🔊 Checking the tests.'])")
        await page.wait_for_timeout(1000)
        own_note = said[said_before:]
        await wait_until(page, "it listens mid-turn", _LISTENING)

        async def readme(route):
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"say": "The readme, got it.", "relay": "and the readme"}))

        await page.unroute("**/api/voice/heard")
        await page.route("**/api/voice/heard", readme)
        said_before = len(said)
        narrated_before = len(host.narrated)
        await host.hear("and the readme")
        await _until(page, "the quiet turn was spoken for", lambda: len(said) > said_before)
        host.narration = "I'm reading the readme."
        await _until(page, "the long quiet was spoken for", lambda: len(said) > said_before + 1)
        # Nothing new to say on the next long quiet spell: still a line.
        host.narration = ""
        await _until(page, "the next long quiet was spoken for",
                     lambda: len(said) > said_before + 2)
        quiet_turn = said[said_before:]
        quiet_asks = host.narrated[narrated_before:]
        await page.unroute("**/api/voice/heard")
        await page.evaluate(_TURN + "(['idle', null])")
        narrated_at_end = len(host.narrated)
        await page.wait_for_timeout(2000)
        after_end = len(host.narrated) - narrated_at_end
        await page.unroute("**/api/voice/sent")
        await page.evaluate(_QUIET + "('60 600')")

        # The fast agent hears it first (#3444): its words are spoken at once in place
        # of the acknowledgement, and its cleaned-up text is what is sent. Noise it
        # drops sends nothing and says nothing, whatever it answered. The 🔊 lines
        # read aloud go with the next phrase. While it thinks, past the second after
        # the words, it still listens, and nothing goes until it answers (#4541).
        fast = []

        async def fast_route(route):
            body = json.loads(route.request.post_data)
            fast.append(body)
            if "watching" in body["text"]:
                answer = {"say": "Okay.", "relay": None}
            else:
                # Past the second after the words, so the page waits on it.
                await asyncio.sleep(3)
                answer = {"say": "Starting on the login bug.", "relay": "Fix the login bug."}
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps(answer))

        await page.route("**/api/voice/heard", fast_route)
        # And then says what it really did with each phrase, for the voice log (#3475).
        reports = []

        async def sent_route(route):
            report = json.loads(route.request.post_data)
            # How long a phrase waited (#3765), the line really said (#3799) and words
            # let go of unsent (#4825) are reported apart; not checked here.
            if "how" in report:
                reports.append(report)
            await route.fulfill(status=204)

        await page.route("**/api/voice/sent", sent_route)
        await wait_until(page, "it listens before the reply", _LISTENING)
        await page.evaluate(_TURN + "(['idle', '🔊 Ready for more.'])")
        for _ in range(120):
            if said[-1] == "Ready for more.":
                break
            await page.wait_for_timeout(50)
        await wait_until(page, "it listens before the fast agent", _LISTENING)
        sent_before = len(sent)
        said_before = len(said)
        await host.hear("fix the log in bag")
        # The fast agent is asked as the words come back (#3765), and the phrase waits
        # for it still listening, with nothing sent (#4541).
        while not fast:
            await page.wait_for_timeout(50)
        await page.wait_for_timeout(1200)
        waiting_state = await page.evaluate(f"({_VOICE_STATE})()")
        waiting_sent = len(sent) - sent_before
        await _until(page, "the fast agent's words were sent", lambda: len(sent) > sent_before)
        await page.wait_for_timeout(500)
        fast_spoken = said[said_before:]
        fast_sent = sent[sent_before:]
        await wait_until(page, "it listens after the fast agent", _LISTENING)
        noise_before = len(said)
        await host.hear("thanks for watching")
        await page.wait_for_timeout(1600)
        noise_spoken = said[noise_before:]
        noise_sent = len(sent) - sent_before - len(fast_sent)
        noise_draft = await page.evaluate(
            "document.querySelector('form.inject-form textarea').value")
        # Sent by hand while the fast agent thinks: that send wins, and the answer
        # does not send the draft a second time (#3448).
        await wait_until(page, "it listens before the hand send", _LISTENING)
        hand_before = len(sent)
        asked_before = len(fast)
        await host.hear("check the readme")
        while len(fast) == asked_before:
            await page.wait_for_timeout(50)
        await page.locator("#composer-controls button[type=submit]:not(.stop-button)").click()
        await page.wait_for_timeout(1500)
        hand_sent = sent[hand_before:]
        await page.unroute("**/api/voice/heard")
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 Done.'])")
        await page.wait_for_timeout(2500)

        # A wake that ends while the fast agent thinks: what was unheard when the
        # words ended still goes with them, and a bare "go ahead" asks for a
        # confirmation (#3520).
        async def wake_route(route):
            await page.evaluate(_TURN + "(['idle', null])")
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"say": "", "relay": "go ahead"}))

        await page.route("**/api/voice/heard", wake_route)
        await wait_until(page, "it listens before the wake", _LISTENING)
        wake_before = len(sent)
        await page.evaluate(_TURN + "(['thinking', null])")
        await host.hear("go ahead")
        await sends(wake_before + 1)
        wake_sent = sent[wake_before:]
        await page.unroute("**/api/voice/heard")

        # A wake that starts and replies after the words ended, while the fast agent
        # thinks: the reply is held until the words are sent, which carry the
        # warning (#3520). The agent is told to say again what it said, so the held
        # reply is never read: only the new reply is (#3771).
        async def late_wake_route(route):
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + "(['idle', '🔊 Shall I pause the batch?'])")
            await asyncio.sleep(2)
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"say": "", "relay": "yes approve that one"}))

        await page.route("**/api/voice/heard", late_wake_route)
        await wait_until(page, "it listens before the late wake", _LISTENING, timeout=6000)
        late_before = len(sent)
        late_said = len(said)
        await host.hear("yes approve that one")
        await sends(late_before + 1)
        late_sent = sent[late_before:]
        await page.unroute("**/api/voice/heard")
        await page.wait_for_timeout(1500)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 First, shall I pause the batch?'])")
        await _until(page, "the new reply was read",
                     lambda: "First, shall I pause the batch?" in said)
        late_heard = said[late_said:]

        # In Jarvis, "lopeta kuuntelu" goes back to waiting (#3540): words without the
        # name are let go of, the agent starting a turn leaves it waiting, and after its
        # reply it waits again rather than listening.
        await wait_until(page, "it listens again", _LISTENING)
        await _pick(page, "jarvis")
        await wait_until(page, "it waits in Jarvis", f"() => ({_VOICE_STATE})() === 'waiting'")
        await mic.click()
        await wait_until(page, "a tap listens", _LISTENING)
        stopped_sent = len(sent)
        await host.hear("Lopeta kuuntelu.")
        await wait_until(page, "it waits for Hey Jarvis", f"() => ({_VOICE_STATE})() === 'waiting'",
                         timeout=6000)
        stopped = [await page.evaluate(f"({_VOICE_STATE})()"),
                   await page.evaluate(_BUBBLE),
                   said[-1], len(sent) - stopped_sent]
        host.doubted |= {"just thinking aloud", "Hey Jarvis, check the build"}
        await host.hear("just thinking aloud")
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.wait_for_timeout(1200)
        stopped_working = [await page.evaluate(f"({_VOICE_STATE})()"), len(sent) - stopped_sent]
        await page.evaluate(_TURN + "(['idle', '🔊 Read while stopped.'])")
        await _until(page, "the reply was read", lambda: "Read while stopped." in said)
        await wait_until(page, "it waits after the reply",
                         f"() => ({_VOICE_STATE})() === 'waiting'", timeout=6000)
        read_stopped = "Read while stopped." in said
        # "Hey Jarvis" starts a message with no tap (#3500). Whisper doubted it all:
        # the words after the name go marked, not the doubt of a phrase let go of
        # before it (#3817).
        await host.hear("Hey Jarvis, check the build")
        await sends(stopped_sent + 1)
        jarvis_sent = sent[stopped_sent:]
        await wait_until(page, "it waits after the message",
                         f"() => ({_VOICE_STATE})() === 'waiting'", timeout=6000)
        # Words after the name that stop mid-thought wait for the rest, listening
        # for it rather than for the name again (#3934 review).

        async def more_route(route):
            text = json.loads(route.request.post_data)["text"]
            more = {"more": True} if text == "there are three" else {}
            body = {"say": "", "relay": text, **more}
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps(body))

        await page.route("**/api/voice/heard", more_route)
        more_before = len(sent)
        # The message just sent settles first, as the name is listened for again.
        await page.wait_for_timeout(1500)
        await host.hear("Hey Jarvis, there are three")
        await wait_until(page, "it listens for the rest", _LISTENING, timeout=6000)
        jarvis_held = len(sent) - more_before
        await host.hear("options to pick from")
        await sends(more_before + 1)
        jarvis_joined = sent[more_before:]
        await page.unroute("**/api/voice/heard")
        await wait_until(page, "it waits after the joined message",
                         f"() => ({_VOICE_STATE})() === 'waiting'", timeout=6000)
        # A long press on 🎤 opens the menu; After replies waits for the name
        # until a reply was read or 🎤 is tapped (#5628), here by `_TAPS_ON`.
        await _hold(page, mic)
        menu = await page.locator("[data-voice-mic-menu]").is_visible()
        await page.locator('[data-voice-mic-mode="after"]').click()
        await wait_until(page, "a tap listens in After replies", _LISTENING)
        # Off from the menu: the microphone is let go of, a reply is still read, and
        # nothing listens until 🎤 is tapped again.
        await _pick(page, "off")
        muted = await page.evaluate(
            f"""() => [({_VOICE_STATE})(), document.querySelector('[data-voice-mic]')
                       .hasAttribute('data-voice-hears'),
                       __mic.stream.getTracks().map((t) => t.readyState)]""")
        await page.evaluate(_TURN + "(['thinking', null])")
        said_before = len(said)
        await page.evaluate(_TURN + "(['idle', '🔊 Read while muted.'])")
        await _until(page, "the muted reply was read", lambda: len(said) > said_before)
        await wait_until(page, "nothing listens after it", f"() => ({_VOICE_STATE})() === 'idle'",
                         timeout=6000)
        muted_after = said[said_before:]
        await _listen_on(page)
        await wait_until(page, "it listens again after Off", _LISTENING)

        # 🎧 tapped mid-reply only stops that reading: 🎧 stays on, the bubble says
        # so (#3779).
        host.hold = True
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 Shall I stop the batch?'])")
        await wait_until(page, "it reads the newer question",
                         f"() => ({_VOICE_STATE})() === 'speaking'", timeout=6000)
        # Read at the press: `_TAPS_ON` taps 🎤 again soon after.
        hushed = await button.evaluate("""(button) => { button.click();
            return [button.getAttribute('aria-pressed'),
              document.querySelector('.voice-control .speech-status').textContent,
              document.documentElement.classList.contains('voice-on')]; }""")
        host.hold = False
        await wait_until(page, "a tap listens after the stop", _LISTENING)
        # Tapped with nothing read, 🎧 goes off and ends voice mode, letting go of the
        # microphone too (#4025).
        await button.click()
        await wait_until(page, "🎧 off ended voice mode",
                         "() => !document.documentElement.classList.contains('voice-on')")
        headphones_off = await page.evaluate("__mic.stream.getTracks().map((t) => t.readyState)")
        # 🎤 alone then listens; a message asks for no 🔊 line and says nothing of what
        # went unheard (#3540).
        await mic.click()
        await wait_until(page, "it listens with reading off", _LISTENING)
        skip_before = len(sent)
        await host.hear("yes approve that one")
        await sends(skip_before + 1)
        skip_sent = sent[skip_before:]
        reading_off = await button.get_attribute("aria-pressed")

        # Both off: voice mode ends and lets go of the microphone.
        await wait_until(page, "🎤 alone turned off after the send",
                         "() => !document.documentElement.classList.contains('voice-on')",
                         timeout=6000)
        held_off = [await page.evaluate("document.documentElement.classList.contains('voice-on')"),
                    await page.evaluate("__mic.stream.getTracks().map((t) => t.readyState)")]

        # In After replies, a turn's 🔊 note is read and it goes on waiting for the
        # name; the turn's reply is read and then it listens (#3456, #5628), with nobody tapping.
        await page.evaluate("""() => document.querySelector('[data-voice-button]')
            .closest('.voice-control').setAttribute('data-voice-idle-seconds', '1')""")
        await page.evaluate("() => clearInterval(window.__tapsOn)")
        await button.click()
        await _pick(page, "after")
        waits = f"() => ({_VOICE_STATE})() === 'waiting'"
        await wait_until(page, "it waits for the name", waits, timeout=6000)
        said_before = len(said)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['thinking', '🔊 Checking the logs.'])")
        await _until(page, "the note was read", lambda: len(said) > said_before)
        await wait_until(page, "it waits again", waits, timeout=6000)
        mid_turn = said[said_before:]
        await page.evaluate(_TURN + "(['idle', '🔊 Logs are clean.'])")
        await wait_until(page, "the turn's end listens", _LISTENING, timeout=6000)

        # The turn ends while its note is still read: the reply follows the note
        # before anything listens.
        await page.evaluate(_TURN + "(['thinking', null])")
        host.hold = 2.5
        said_before = len(said)
        await page.evaluate("""() => { window.__modes = [];
            document.addEventListener('agentdeck:voice-state',
              (e) => __modes.push(e.detail.mode)); }""")
        await page.evaluate(_TURN + "(['thinking', '🔊 Still checking.'])")
        await wait_until(page, "the note is being read",
                         f"() => ({_VOICE_STATE})() === 'speaking'", timeout=6000)
        host.hold = False
        await page.evaluate(_TURN + "(['idle', '🔊 All done.'])")
        await _until(page, "the reply was read", lambda: "All done." in said[said_before:],
                     timeout_ms=10000)
        await wait_until(page, "it listens after the reply", _LISTENING, timeout=6000)
        overlap = said[said_before:]
        modes = await page.evaluate("__modes")
        await browser.close()

    assert errors == []
    assert overlap == ["Still checking.", "All done."]
    reading = modes[modes.index("speaking"):modes.index("listening")]
    assert reading.count("speaking") == 2 and "waiting" not in reading
    assert mid_turn == ["Checking the logs."]
    assert started == [["Voice mode on."], "true"]
    assert after_cancel == 1
    assert 660 not in cancel_tones and 880 in cancel_tones, cancel_tones
    assert "add+a+test+for+it" in sent[0] or "add a test for it" in sent[0]
    assert VOICE_LINE.split(" ")[0] in sent[0]
    assert len(stops) == 1
    assert len(sent) == 15  # the held Jarvis message is one more (#3934)
    assert "also+check+the+docs" in sent[1] or "also check the docs" in sent[1]
    # Only a message said with something unheard says so (#3520): the second 🔊 note
    # of a turn is not read, and the wake's turn was not started from here.
    wake = sent.index(wake_sent[0])
    late = sent.index(late_sent[0])
    skip = sent.index(skip_sent[0])
    assert [i for i, body in enumerate(sent) if "had not heard" in body] == [
        0, 1, 2, 4, wake, late]
    assert VOICE_LINE.split(" ")[0] not in skip_sent[0] and sent.index(skip_sent[0]) == skip
    assert "which was: “Done.”." in late_sent[0]
    assert "Shall I pause the batch?" not in late_heard, late_heard
    assert late_heard[-1] == "First, shall I pause the batch?", late_heard
    assert "which was: nothing yet." in sent[0]
    assert "which was: “Done.”." in wake_sent[0]
    assert [i for i, body in enumerate(sent) if SHORT_ANSWER_LINE in body] == [4, wake]
    assert "which was: “On it, checking the logs.”." in sent[2]
    tail = UNHEARD_LINE.split("}. ")[1]
    assert f"which was: “About fifty euros.”. {tail}\r\n\r\n{SHORT_ANSWER_LINE}" in sent[4]
    assert early == 0 and ("and+the+changelog" in sent[2] or "and the changelog" in sent[2])
    assert noted == ["On it, checking the logs."]
    assert short_turn == ["All green."]
    assert unseen_turn == ["About fifty euros."]
    assert background_turn == ["The phone agent is on it."], background_turn
    # Read at once, not after the 1.2 s settle; never the midway line.
    assert status_first[0] == ["The status came first."], status_first
    assert status_first[1] < 0.9, status_first
    assert crowded == ["First of three.", "Second of three.", "Third of three."], crowded
    assert noted_after == ["Reply A.", "Reply B.", "Note of C.", "C is done."], noted_after
    assert queued_turn == ["The real end."], queued_turn
    ack = "Got it, working on it."
    assert idle_send == [] and own_note == ["Checking the tests."]
    assert quiet_turn == ["The readme, got it.", "I'm reading the readme.",
                          "Still working on it."], quiet_turn
    # The chat's own note came first, so "The tests, got it." was never said, and the
    # voice log is not told it was.
    # Each line said goes on its quiet check's entry; the phrase's own line on the
    # phrase's entry too.
    assert spoken == ["The readme, got it.", "The readme, got it.", "I'm reading the readme.",
                      "Still working on it."]
    assert [(a["session_key"], a["run"] > "", a["lang"]) for a in quiet_asks[:2]] == [
        ("codex:test:sid", True, "en")] * 2
    assert 0 <= quiet_asks[0]["seconds"] <= 2 and quiet_asks[1]["seconds"] >= 1
    assert after_end == 0
    # Its line for the phrase is said only if the chat stays quiet (#3799).
    assert fast_spoken == []
    assert waiting_state == "listening" and waiting_sent == 0
    assert len(fast_sent) == 1 and ("Fix the login bug." in fast_sent[0]
                                    or "Fix+the+login+bug." in fast_sent[0])
    assert "log in bag" not in fast_sent[0] and "log+in+bag" not in fast_sent[0]
    assert noise_sent == 0 and noise_draft == "" and noise_spoken == []
    assert len(hand_sent) == 1 and "readme" in hand_sent[0]
    assert [(r["id"], r["text"], r["how"]) for r in reports] == [
        (fast[0]["id"], "Fix the login bug.", "sent"),
        (fast[1]["id"], None, "not sent: taken as noise"),
        (fast[2]["id"], None, "not sent: sent by hand meanwhile"),
        (reports[3]["id"], "go ahead", "sent"),
        (reports[4]["id"], "yes approve that one", "sent"),
        (reports[5]["id"], "[unsure: check the build]", "sent as heard: no answer in time"),
        (reports[6]["id"], None, "not sent: held for the rest"),
        (reports[7]["id"], "there are three options to pick from", "sent"),
        (reports[8]["id"], "yes approve that one", "sent as heard: no answer in time"),
    ]
    assert [f["session_key"] for f in fast] == ["codex:test:sid"] * 3
    assert fast[0]["text"].lower().startswith("fix the log in bag")
    # Each 🔊 line goes once; the server keeps it whether or not an answer came.
    assert [f["aloud"] for f in fast] == [["Ready for more."], [], []]
    # Read a sentence at a time (#3480).
    assert [t for t in marked if t != ack] == ["Done.", "The test passes."], marked
    for code in ("rm -rf", "https", "/var", "src/", "parser.py", "parse_all", "auth"):
        assert code not in unmarked + " ".join(marked), code
    assert "and/or a retry" in unmarked
    # Past the old 300 characters, and under the 600 read now (#4115).
    assert "Those were the last words." in unmarked
    assert unmarked.startswith("Fixed it in") and unmarked.endswith("More on screen.")
    assert stopped == ["waiting", None,
                       "OK, only after Hey Jarvis.", 0]
    assert menu is True
    assert stopped_working == ["waiting", 0]
    assert read_stopped
    assert len(jarvis_sent) == 1 and ("check+the+build" in jarvis_sent[0]
                                      or "check the build" in jarvis_sent[0])
    assert "Jarvis" not in jarvis_sent[0]
    assert jarvis_held == 0 and len(jarvis_joined) == 1
    assert "there are three options to pick from" in jarvis_joined[0].replace("+", " ")
    assert muted == ["idle", False, ["ended"]]
    assert muted_after == ["Read while muted."]
    assert hushed == ["true", "Stopped reading", True]
    assert headphones_off == ["ended"]
    assert reading_off == "false"
    assert held_off == [False, ["ended"]]


# The runtime's draft of the 🔊 block being written (#4543), as the stream swaps it
# into the hidden slot.
_DRAFT = """
((d) => {
  const slot = document.getElementById('voice-draft-slot');
  const span = document.createElement('span');
  span.setAttribute('data-draft', JSON.stringify(Object.assign(
    { block: 0, complete: false, stop_reason: '', voice: 'first' }, d)));
  slot.replaceChildren(span);
  slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
})
"""

# The finished line of message `id`, as the transcript renders it.
_LINE = """
(([id, reply]) => {
  const transcript = document.querySelector('.transcript');
  const row = document.createElement('div');
  row.id = 'event-' + id;
  row.className = 'ev assistant';
  row.dataset.messageId = id;
  row.innerHTML = '<div class="ev-text"></div>';
  // Raw text, or HTML as the page's markdown pass renders it.
  const text = row.querySelector('.ev-text');
  if (reply.startsWith('<')) text.innerHTML = reply; else text.textContent = reply;
  transcript.appendChild(row);
  transcript.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
})
"""


@pytest.mark.browser
async def test_voice_mode_reads_the_first_note_while_it_is_written(tmp_path):
    """The turn's first 🔊 paragraph is read from its draft, a sentence at a time,
    and its finished line is not read again; a later one waits for the end of the
    turn and is then read from the draft too (#4543)."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        said = host.said
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await page.evaluate(_QUIET + "('60 600')")
        await _voice_on(page)
        await wait_until(page, "it listens after saying it is on", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens while the agent works", _LISTENING)

        # The first whole sentence is read before the agent has finished the line.
        said_before = len(said)
        await page.evaluate(_DRAFT + "({message_id: 'm1', text: '🔊 On it, checking the logs.'})")
        await _until(page, "the first sentence was read", lambda: len(said) > said_before)
        await page.evaluate(_DRAFT + """({message_id: 'm1', complete: true,
            text: '🔊 On it, checking the logs. Then the docs.'})""")
        await _until(page, "the next sentence was read",
                     lambda: any("docs" in text for text in said[said_before:]))
        # Its finished line lands, and the turn ends with it as the last reply.
        await page.evaluate(_LINE + "(['m1', '🔊 On it, checking the logs. Then the docs.'])")
        await wait_until(page, "it listens after the note", _LISTENING)
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(1500)
        first = said[said_before:]

        # The fast agent is told each paragraph read early once, whole.
        fast = []

        async def fast_route(route):
            fast.append(json.loads(route.request.post_data))
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"say": "Okay.", "relay": None}))

        await page.route("**/api/voice/heard", fast_route)
        await wait_until(page, "it listens before the fast agent", _LISTENING)
        await host.hear("thanks for that")
        await _until(page, "the fast agent was asked", lambda: fast)
        await page.wait_for_timeout(1500)
        await page.unroute("**/api/voice/heard")
        await wait_until(page, "it listens after the fast agent", _LISTENING)

        # A later 🔊 block is not read while the turn may go on; once its message
        # ends the turn it is.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the next turn", _LISTENING)
        await page.evaluate(
            _DRAFT + "({message_id: 'n1', complete: true, text: '🔊 Starting now.'})")
        await _until(page, "the next turn's note was read",
                     lambda: "Starting now." in said)
        await wait_until(page, "it listens after that note", _LISTENING)
        said_before = len(said)
        await page.evaluate(_DRAFT + """({message_id: 'n2', voice: 'later',
            text: '🔊 All done here. '})""")
        await page.wait_for_timeout(600)
        early = said[said_before:]
        await page.evaluate(_DRAFT + """({message_id: 'n2', voice: 'later', complete: true,
            stop_reason: 'end_turn', text: '🔊 All done here. '})""")
        await _until(page, "the reply was read", lambda: len(said) > said_before)
        await page.evaluate(_LINE + "(['n2', '🔊 All done here.'])")
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(1500)
        last = said[said_before:]

        # A later 🔊 paragraph with more text after it is the final answer: it is read
        # while the agent still writes the rest (#4924), and not again at the turn's
        # end. One whose message ended in a tool call is not, even with more text.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the answer turn", _LISTENING)
        await page.evaluate(
            _DRAFT + "({message_id: 'f1', complete: true, text: '🔊 Checking it.'})")
        await _until(page, "the answer turn's note was read", lambda: "Checking it." in said)
        await wait_until(page, "it listens after the answer turn's note", _LISTENING)
        said_before = len(said)
        # In the runtime's order: the block's end, then the message's stop reason.
        for reason in ("", "tool_use"):
            await page.evaluate(_DRAFT + "({message_id: 'f2', voice: 'later', complete: true,"
                                f" stop_reason: {json.dumps(reason)},"
                                " text: '🔊 One more look.\\n\\nDetail here.'})")
            await page.wait_for_timeout(200)
        await page.evaluate(_DRAFT + """({message_id: 'f3', voice: 'later',
            text: '🔊 It is fixed. The test passes.\\n\\n'})""")
        await page.wait_for_timeout(600)
        undone = said[said_before:]
        await page.evaluate(_DRAFT + """({message_id: 'f3', voice: 'later',
            text: '🔊 It is fixed. The test passes.\\n\\nThe cause was a typo.\\n'})""")
        await _until(page, "the answer was read before the turn ended",
                     lambda: len(said) > said_before)
        await wait_until(page, "it listens after the answer", _LISTENING)
        await page.evaluate(_LINE + """(['f3',
            '<p>🔊 It is fixed. The test passes.</p><p>The cause was a typo.</p>'])""")
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(1500)
        answer = said[said_before:]

        # A finished line that says something else than what was read: the reading
        # stops and the line is read from its start.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the third turn", _LISTENING)
        said_before = len(said)
        await page.evaluate(_DRAFT + "({message_id: 'p1', text: '🔊 Looking at it.'})")
        await _until(page, "the draft was read", lambda: len(said) > said_before)
        await page.evaluate(_LINE + "(['p1', '🔊 Found it instead. All good.'])")
        await _until(page, "the line was read whole",
                     lambda: any("Found it" in text for text in said[said_before:]))
        await page.wait_for_timeout(600)
        changed = said[said_before:]
        await wait_until(page, "it listens after the line", _LISTENING)
        await page.evaluate(_TURN + "(['idle', null])")

        # A list straight after the 🔊 line ends the paragraph, as on the page.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the fourth turn", _LISTENING)
        said_before = len(said)
        await page.evaluate(_DRAFT + "({message_id: 'q1', text: '🔊 Two things.\\n- one'})")
        await _until(page, "the listed note was read", lambda: len(said) > said_before)
        await page.evaluate(
            _LINE + "(['q1', '<p>🔊 Two things.</p><ul><li>one</li></ul>'])")
        await wait_until(page, "it listens after the listed note", _LISTENING)
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(1500)
        listed = said[said_before:]

        # A 🎧 tap stops an early read: its line, landing later, is not read again.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the fifth turn", _LISTENING)
        said_before = len(said)
        host.hold = True
        await page.evaluate(_DRAFT + "({message_id: 'r1', text: '🔊 Long one here.'})")
        await _until(page, "the long note started", lambda: len(said) > said_before)
        await page.wait_for_timeout(300)
        await page.locator("form.inject-form [data-voice-button]").click()
        host.hold = False
        await page.evaluate(_LINE + "(['r1', '🔊 Long one here. And more.'])")
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(1500)
        tapped = said[said_before:]

        # From here what is heard goes to the chat, with what went unheard.
        sent = []

        async def inject(route):
            sent.append(unquote_plus(route.request.post_data or ""))
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"})

        async def relay(route):
            text = json.loads(route.request.post_data)["text"]
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"say": None, "relay": text}))

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/voice/heard", relay)

        # No next sentence for 6 s while the reading waits for one: the paragraph
        # was not heard whole, and its finished line is read from its start. Words
        # said meanwhile go saying so, naming the last paragraph heard whole.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the sixth turn", _LISTENING)
        said_before = len(said)
        await page.evaluate(_DRAFT + "({message_id: 's1', text: '🔊 Stalled one.'})")
        await _until(page, "the stalled note started", lambda: len(said) > said_before)
        await page.wait_for_timeout(6500)
        stalled_state = await page.evaluate(f"({_VOICE_STATE})()")
        await host.hear("what was that")
        await _until(page, "the words after the stall were sent", lambda: sent)
        stalled_sent = sent[-1]
        await page.evaluate(_LINE + "(['s1', '🔊 Stalled one. Then more.'])")
        await _until(page, "the stalled line was read whole",
                     lambda: any("Then more" in text for text in said[said_before:]))
        await wait_until(page, "it listens after the stalled line", _LISTENING)
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(1500)
        stalled = said[said_before:]

        # Cut by a tap on 🎤 in its second sentence: the reading stops, the words go saying
        # the first of its two sentences was heard (#5139), and its line, landing
        # later, is not read again.
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the seventh turn", _LISTENING)
        said_before = len(said)
        host.held = {"Talked over"}
        await page.evaluate(
            _DRAFT + "({message_id: 't1', text: '🔊 Heard first. Talked over here.'})")
        await _until(page, "the talked-over sentence started",
                     lambda: any("Talked over" in text for text in said[said_before:]))
        await page.wait_for_timeout(600)
        await page.locator("form.inject-form [data-voice-mic]").click()
        await wait_until(page, "the tap listens", _LISTENING)
        await host.hear("wait a moment")
        talk_state = await page.evaluate(f"({_VOICE_STATE})()")
        await _until(page, "the words over the reading were sent", lambda: len(sent) > 1)
        talked_sent = sent[-1]
        host.held = set()
        await page.evaluate(_LINE + "(['t1', '🔊 Heard first. Talked over here. And more.'])")
        await page.evaluate(_TURN + "(['idle', null])")
        await page.wait_for_timeout(1500)
        talked = said[said_before:]

        # The answer to those words is read from its draft: its waits say so (#4543).
        reports = []

        async def report(route):
            reports.append(json.loads(route.request.post_data))
            await route.fulfill(status=204)

        add_row = """([role, seq, id, text]) => {
          const row = document.createElement('div');
          row.className = 'ev ' + role;
          row.dataset.eventSeq = seq;
          if (id) { row.id = 'event-' + id; row.dataset.messageId = id; }
          row.innerHTML = '<div class="ev-text"></div>';
          row.querySelector('.ev-text').textContent = text;
          const transcript = document.querySelector('.transcript');
          transcript.appendChild(row);
          transcript.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
        }"""
        await page.route("**/api/voice/sent", report)
        await page.evaluate(add_row, ["user", "9000", None, "wait a moment"])
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the eighth turn", _LISTENING)
        await page.evaluate(_DRAFT + "({message_id: 'u1', text: '🔊 Waiting now.'})")
        await _until(page, "the answer was timed",
                     lambda: any("voice" in r.get("timing", {}) for r in reports))
        await page.evaluate(_LINE + "(['u1', '🔊 Waiting now.'])")
        await page.evaluate(_TURN + "(['idle', null])")
        await wait_until(page, "it listens after the draft answer", _LISTENING)
        drafted = list(reports)

        # An answer read only from its finished line is not marked.
        reports.clear()
        await host.hear("and the other one")
        await _until(page, "the next words were sent", lambda: len(sent) > 2)
        await page.evaluate(add_row, ["user", "9100", None, "and the other one"])
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(add_row, ["assistant", "9101", "w1", "🔊 Line only."])
        await page.evaluate(_TURN + "(['idle', null])")
        await _until(page, "the line answer was timed",
                     lambda: any("voice" in r.get("timing", {}) for r in reports))
        lined = list(reports)

        # Its finished line lands while the draft's sound is still being made: the
        # answer was not heard before its line, so it is not marked either.
        await wait_until(page, "it listens after the line answer", _LISTENING)
        reports.clear()
        await host.hear("and a third")
        await _until(page, "the third words were sent", lambda: len(sent) > 3)
        await page.evaluate(add_row, ["user", "9200", None, "and a third"])
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens on the last turn", _LISTENING)
        host.hang = True
        said_before = len(said)
        await page.evaluate(_DRAFT + "({message_id: 'x1', text: '🔊 Late sound.'})")
        await _until(page, "the draft's sound was asked for", lambda: len(said) > said_before)
        await page.evaluate(add_row, ["assistant", "9201", "x1", "🔊 Late sound."])
        host.hang = False
        for route in host.hung:
            await route.fulfill(status=200, body=_silent_wav(seconds=0.2),
                                content_type="audio/wav")
        host.hung.clear()
        await page.evaluate(_TURN + "(['idle', null])")
        await _until(page, "the late answer was timed",
                     lambda: any("voice" in r.get("timing", {}) for r in reports))
        late = list(reports)
        await browser.close()

    assert errors == []
    aloud = fast[0]["aloud"]
    assert [a for a in aloud if "checking the logs" in a] == [
        "On it, checking the logs. Then the docs."
    ], aloud
    assert first == ["On it, checking the logs.", "Then the docs."]
    assert early == []
    assert last == ["All done here."]
    assert undone == []
    assert answer == ["It is fixed.", "The test passes."]
    assert changed[0] == "Looking at it."
    assert " ".join(changed[1:]) == "Found it instead. All good."
    assert listed == ["Two things."]
    assert tapped == ["Long one here."]
    assert stalled[0] == "Stalled one." and stalled_state != "speaking", stalled_state
    assert " ".join(stalled[1:]) == "Stalled one. Then more.", stalled
    assert talked == ["Heard first.", "Talked over here."], (talked, talk_state)
    # Heard whole or not at all: a paragraph cut short is never the one named.
    assert "what was that" in stalled_sent and "they had not heard everything" in stalled_sent
    assert "which was: “Two things.”" in stalled_sent, stalled_sent
    # Stalled after its only sentence, waiting for more: that sentence was heard, and
    # the line says so rather than "the first 1 of the 1" (#5139).
    assert "“Two things.”, and then every sentence written so far of the next reading, " \
        "stopped while more was still being written: “Stalled one.”." in stalled_sent, \
        stalled_sent
    assert "wait a moment" in talked_sent and "they had not heard everything" in talked_sent
    # Its draft was still being written, so the count is of what it had then.
    assert "which was: “Stalled one. Then more.”, and then the first 1 of the 2 sentences " \
        "written so far of the next reading, which was cut off: “Heard first.”. Do not take" \
        in talked_sent, talked_sent
    # It asks for no repeat of the whole, only of what truly matters (#5139).
    assert "do not repeat it by default" in talked_sent
    voiced = [r["timing"] for r in drafted if "voice" in r.get("timing", {})]
    assert voiced and all(t.get("draft") is True for t in voiced), drafted
    lined_timing = [r["timing"] for r in lined if "timing" in r]
    assert lined_timing and not any("draft" in t for t in lined_timing), lined
    late_timing = [r["timing"] for r in late if "voice" in r.get("timing", {})]
    assert late_timing and not any("draft" in t for t in late_timing), late


def test_clear_words_skip_the_fast_agent_only_with_whisper():
    """#4924: only Whisper scores its words, so with Parakeet no words are known to be
    clear and every phrase waits for the fast agent."""
    from agentdeck.config import SpeechConfig

    assert SpeechConfig(engine="whisper").sends_clear_words is True
    assert SpeechConfig(engine="parakeet").sends_clear_words is False
    assert SpeechConfig(engine="whisper", skip_helper_when_clear=False).sends_clear_words is False


@pytest.mark.browser
async def test_voice_mode_sends_clear_words_without_the_fast_agent(tmp_path):
    """#4924: with `skip_helper_when_clear` on, words with nothing doubted go to the
    chat at once, as heard, while the fast agent is still asked for the voice log;
    words Whisper doubted, or an ask to go back to the deck chat, still wait for it."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["voice_skip_clear"] = True
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        sent, asks, reports = [], [], []
        release = asyncio.Event()

        async def inject(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"})

        async def heard(route):
            # The fast agent answers only once let go.
            asks.append(json.loads(route.request.post_data)["text"])
            await release.wait()
            with contextlib.suppress(Exception):
                await route.fulfill(status=200, content_type="application/json",
                                    body=json.dumps({"say": "", "relay": asks[-1]}))

        async def report(route):
            body = json.loads(route.request.post_data)
            if body.get("how"):
                reports.append((body.get("text"), body["how"]))
            await route.fulfill(status=204)

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/voice/heard", heard)
        await page.route("**/api/voice/sent", report)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await _voice_on(page)
        await wait_until(page, "it listens", _LISTENING)

        # Clear words: sent while the fast agent has not answered.
        await host.hear("check the build")
        await _until(page, "clear words were sent", lambda: sent)
        clear = [len(sent), list(asks), release.is_set()]
        await wait_until(page, "it listens after the send", _LISTENING, timeout=6000)

        # Doubted words wait for it.
        host.doubted.add("fix the log in bag")
        await host.hear("fix the log in bag")
        await _until(page, "the fast agent was asked", lambda: len(asks) == 2)
        await page.wait_for_timeout(1500)
        doubted_waited = len(sent)
        release.set()
        await _until(page, "the doubted words were sent", lambda: len(sent) == 2)
        await wait_until(page, "it listens again", _LISTENING, timeout=6000)

        # So does an ask to go back to the deck chat.
        release.clear()
        await host.hear("go back to the deck chat")
        await _until(page, "the fast agent was asked again", lambda: len(asks) == 3)
        await page.wait_for_timeout(1500)
        back_waited = len(sent)
        release.set()
        await _until(page, "the deck chat ask was sent", lambda: len(sent) == 3)
        await wait_until(page, "it listens once more", _LISTENING, timeout=6000)

        # The deck by its full name waits too (#4924 review: "AgentDeck" hid "deck").
        release.clear()
        await host.hear("go to the AgentDeck chat")
        await _until(page, "the fast agent was asked a fourth time", lambda: len(asks) == 4)
        await page.wait_for_timeout(1500)
        named_waited = len(sent)
        release.set()
        await _until(page, "the named ask was sent", lambda: len(sent) == 4)
        await _until(page, "every send was reported", lambda: len(reports) == 4)
        await browser.close()

    assert clear == [1, ["check the build"], False]
    assert "check+the+build" in sent[0] or "check the build" in sent[0]
    assert doubted_waited == 1
    assert back_waited == 2
    assert named_waited == 3
    assert [how for _, how in reports] == [
        "sent as heard: clear words", "sent", "sent", "sent"]


@pytest.mark.browser
async def test_voice_mode_follows_the_box_to_the_side_chat(tmp_path, monkeypatch):
    """Voice mode follows the box's Main / Side switch (#4349), on the side chat the deck
    renders and streams: on Side chat the words go to the side chat with the 🔊 line, its
    message card goes once its line lands, and only its replies are read; a main reply
    that lands meanwhile is never read, and the next main message says it went unheard."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from conftest import async_playwright, wait_until
    from test_side_chat import _assistant, _claude_app_with_turns, _prompt, _served, _text

    from agentdeck.models import Capability, InjectResult, Session, SessionStatus
    from agentdeck.providers import PROVIDERS
    from agentdeck.voice_mode import VOICE_LINE

    claude = PROVIDERS["claude_code"]
    monkeypatch.setattr(claude, "fork_refusal", lambda account, session: None)
    monkeypatch.setattr(claude, "newest_fork", lambda account, session: (7, "b-end"))
    app = _claude_app_with_turns(tmp_path)
    app.state.templates.env.globals["host_speech"] = True
    proj = tmp_path / "projects" / "-tmp"
    main_file, side_file = proj / "sid1.jsonl", proj / "sid3.jsonl"
    side_file.write_text(main_file.read_text())
    state = app.state.app_state
    state.update_session(replace(
        state.sessions["claude_code:test:sid1"],
        capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
    ))
    state.update_session(Session(
        key="claude_code:test:sid3", account_key="claude_code:test", session_id="sid3",
        status=SessionStatus.IDLE, cwd=tmp_path,
        capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
    ))
    app.state.injector.can_queue = lambda session_key: True
    state.reserve_chat_fork("tok", "claude_code:test:sid1", 7, None, kind="side", cut_ref="b-end")
    state.bind_session_token("tok", "claude_code:test:sid3")
    side_sent = []

    async def start(account, session, provider, message, images, **kwargs):
        side_sent.append((session.key, message))
        return InjectResult(True)

    monkeypatch.setattr(app.state.injector, "start", start)

    def append(path, *rows):
        """Lines written to a chat's transcript, and the scan noticing them, which is
        what wakes that chat's stream."""
        with path.open("a") as out:
            out.writelines(json.dumps(row) + "\n" for row in rows)
        key = f"claude_code:test:{path.stem}"
        state.update_session(replace(state.sessions[key], last_activity=datetime.now(UTC)))

    async with _served(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        said = host.said
        main_sent, errors = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def main_send(route):
            main_sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        await page.route("**/sessions/claude_code:test:sid1/inject", main_send)
        await page.goto(f"{base_url}/sessions/claude_code:test:sid1")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await page.wait_for_function("() => !!window.agentdeckSidePanel")
        await page.evaluate(_QUIET + "('60 600')")
        await _voice_on(page)
        await wait_until(page, "it listens after saying it is on", _LISTENING)

        # To the side chat by its tap: it says where it is, and words go there with the
        # 🔊 line, shown as written until their line lands.
        await page.locator('[data-side-mode="side"]').click()
        await page.wait_for_function("() => document.querySelector('[data-side-status]')")
        await _until(page, "it said it is on the side chat", lambda: "Side chat." in said)
        await wait_until(page, "it listens on the side chat", _LISTENING)
        await host.hear("look at the side question")
        await _until(page, "the side chat got the words", lambda: bool(side_sent))
        pending = page.locator(".side-view-pending")
        card_text = await pending.inner_text()
        await wait_until(page, "it listens after the side send", _LISTENING)

        # The side chat's line and reply land through its own stream, and the main chat's
        # meanwhile through the chat's: only the side reply is read.
        said_before = len(said)
        append(main_file, _prompt("main again"), _assistant("c-end", _text("🔊 Main answer.")))
        await page.wait_for_function(
            "() => document.querySelector('.session-detail .transcript')"
            ".textContent.includes('Main answer.')")
        append(side_file, _prompt(side_sent[0][1]),
               _assistant("s-end", _text("🔊 Side answer.")))
        await _until(page, "the side reply was read", lambda: "Side answer." in said)
        await page.wait_for_function(
            "() => document.querySelector('[data-side-status] .session-head')")
        await wait_until(page, "the card went once its line landed",
                         "() => !document.querySelector('.side-view-pending')")
        await page.wait_for_timeout(1500)
        on_side = said[said_before:]

        # Back on the main chat its reply is still not read; the next message says so.
        await wait_until(page, "it listens before going back", _LISTENING)
        await page.locator('[data-side-mode="main"]').click()
        await _until(page, "it said it is on the main chat", lambda: "Main chat." in said)
        await wait_until(page, "it listens on the main chat", _LISTENING)
        await page.wait_for_timeout(1000)
        back_main = said[said_before:]
        await host.hear("what did the main chat say")
        await _until(page, "the main chat got the words", lambda: bool(main_sent))
        await browser.close()
    await app.state.injector.stop()

    assert errors == []
    assert [key for key, _ in side_sent] == ["claude_code:test:sid3"]
    assert "look at the side question" in side_sent[0][1] and VOICE_LINE in side_sent[0][1]
    assert card_text == "look at the side question"
    assert on_side == ["Side answer."], on_side
    assert "Main answer." not in back_main, back_main
    # The main chat's own last line heard, not the side chat's.
    assert "had not heard" in main_sent[0] and "which was: nothing yet." in main_sent[0]


async def _until(page, what, check, timeout_ms=6000):
    """Waits for `check()`, a test-side condition such as a route's count, to be true."""
    for _ in range(timeout_ms // 50):
        if check():
            return
        await page.wait_for_timeout(50)
    raise AssertionError(f"never happened: {what}")


# The page as hidden or shown, as a tab switch reports it; and every stream it closes.
_HIDE = """
((hidden) => {
  window.__hidden = hidden;
  document.dispatchEvent(new Event('visibilitychange'));
})
"""
_VISIBILITY = """
(() => {
  window.__hidden = false;
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.__hidden });
  Object.defineProperty(document, 'visibilityState', { configurable: true,
    get: () => (window.__hidden ? 'hidden' : 'visible') });
  window.__closed = 0;
  const close = EventSource.prototype.close;
  EventSource.prototype.close = function () { window.__closed += 1; return close.call(this); };
})();
"""
# Every AudioContext the page makes, so a test can suspend them as a phone does a
# background tab's audio.
_CONTEXTS = """
(() => {
  const Real = window.AudioContext;
  window.__contexts = [];
  window.AudioContext = class extends Real {
    constructor(...a) { super(...a); window.__contexts.push(this); }
  };
})();
"""


@pytest.mark.browser
async def test_voice_mode_goes_on_in_a_hidden_tab_and_says_what_the_browser_refused(tmp_path):
    """With the page hidden it keeps the stream open, reads the reply and listens on
    (#3408). A reading the browser never starts playing there pauses voice mode with
    that reason, and the tap that resumes reads the reply it missed; so does a reading
    whose audio stops moving after a tab switch, a tab frozen mid-reply, and a working
    turn's 🔊 note cut off the same way. Off while hidden, the stream closes as
    before. A recording that stops in the background is tested below
    (`test_host_listening_pauses_when_a_background_tab_loses_its_audio`)."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    state = """() => ({ mode: document.querySelector('[data-voice-button]')
                         .getAttribute('data-voice-state'),
                       status: document.querySelector(
                           'form.inject-form .voice-control .speech-status')
                         .textContent, closed: __closed })"""
    resting = f"() => ({_VOICE_STATE})() === 'resting'"
    speaking = f"() => ({_VOICE_STATE})() === 'speaking'"
    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(
            playwright, base_url, phone=False, scripts=(_VISIBILITY, _CONTEXTS))
        said = host.said
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        await _voice_on(page)
        await wait_until(page, "voice mode listens", _LISTENING)

        await page.evaluate(_HIDE + "(true)")
        hidden = await page.evaluate(state)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 First reply.'])")
        await _until(page, "the hidden page read the reply", lambda: "First reply." in said)
        await wait_until(page, "the hidden page listens after it", _LISTENING)

        # The browser never starts playing in the background: paused, the reply unread.
        host.hang = True
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 Second reply.'])")
        await wait_until(page, "speaking pauses", """() => document.querySelector(
            'form.inject-form .voice-control .speech-status').textContent.includes('speak')""",
                         timeout=10000)
        no_speak = await page.evaluate(state)
        host.hang = False
        await page.evaluate(_HIDE + "(false)")
        await button.click()
        await _until(page, "the tap read the missed reply",
                     lambda: said.count("Second reply.") == 2)

        # Audio the browser stops after a tab switch mid-reply, and a tab frozen
        # mid-reply: each pauses with its reason, the reply unread.
        cut_off = {}
        for kind in ("hidden", "frozen"):
            await wait_until(page, "it listens", _LISTENING)
            host.hold = True
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + f"(['idle', '🔊 Reply {kind}.'])")
            await wait_until(page, "it speaks", speaking)
            if kind == "hidden":
                await page.evaluate(_HIDE + "(true)")
                await page.evaluate("__contexts.forEach((ctx) => ctx.suspend())")
            else:
                await page.evaluate("""() => { document.dispatchEvent(new Event('freeze'));
                                               document.dispatchEvent(new Event('resume')); }""")
            await wait_until(page, "the cut-off reading pauses", resting, timeout=10000)
            cut_off[kind] = await page.evaluate(state)
            host.hold = False
            await page.evaluate("__contexts.forEach((ctx) => ctx.resume())")
            await page.evaluate(_HIDE + "(false)")
            await button.click()
            await _until(page, "the tap read the cut-off reply again",
                         lambda kind=kind: said.count(f"Reply {kind}.") == 2)

        # A question paused in the background, its replay then skipped with a tap: the
        # answer says it was not heard and names the last line heard in full (#3520).
        sent = []

        async def inject(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await wait_until(page, "it listens", _LISTENING)
        host.hold = True
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 Shall I stop the batch?'])")
        await wait_until(page, "it speaks", speaking)
        await page.evaluate(_HIDE + "(true)")
        await page.evaluate("__contexts.forEach((ctx) => ctx.suspend())")
        await wait_until(page, "the cut-off question pauses", resting, timeout=10000)
        await page.evaluate("__contexts.forEach((ctx) => ctx.resume())")
        await page.evaluate(_HIDE + "(false)")
        # Shown again, a timer from before the pause may read it again by itself;
        # otherwise the tap that resumes does.
        await page.wait_for_timeout(1000)
        if await page.evaluate(f"({_VOICE_STATE})()") == "resting":
            await button.click()
        await wait_until(page, "it speaks the question again", speaking)
        # Still reading a moment later: no timer left from before listens over it.
        await page.wait_for_timeout(600)
        replayed = [
            said.count("Shall I stop the batch?"),
            await page.evaluate(f"({_VOICE_STATE})()"),
        ]
        # Skipped: a 🎧 tap while it reads stops only that reading (#3779).
        await button.click()
        host.hold = False
        await wait_until(page, "the skip listens", _LISTENING)
        await host.hear("yes approve that one")
        await _until(page, "the answer was sent", lambda: bool(sent), timeout_ms=10000)

        # A working turn's 🔊 note cut off the same way is read again by the tap,
        # while the agent still works.
        await wait_until(page, "it listens", _LISTENING)
        host.hold = True
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['thinking', '🔊 Working on it.<br><br>Details.'])")
        await wait_until(page, "the note is spoken", speaking)
        await page.evaluate(_HIDE + "(true)")
        await page.evaluate("__contexts.forEach((ctx) => ctx.suspend())")
        await wait_until(page, "the cut-off note pauses", resting, timeout=10000)
        # Observe After replies itself. The test's automatic mic tap would
        # otherwise race the turn end and could open listening on its own.
        await page.evaluate("() => clearInterval(window.__tapsOn)")
        host.hold = False
        await page.evaluate("__contexts.forEach((ctx) => ctx.resume())")
        await page.evaluate(_HIDE + "(false)")
        await button.click()
        await _until(page, "the tap read the cut-off note again",
                     lambda: said.count("Working on it.") == 2)
        # The host records the request before it even returns the audio.
        # Finish the replay while the agent still works, then end its turn.
        waiting = f"() => ({_VOICE_STATE})() === 'waiting'"
        await wait_until(page, "the replay finished and waits for the name", waiting)
        await page.evaluate(_TURN + "(['idle', null])")

        await wait_until(page, "it listens again", _LISTENING, timeout=8000)
        # Turned off while hidden, the stream closes.
        await page.evaluate(_HIDE + "(true)")
        before_off = await page.evaluate("__closed")
        # 🎧 tapped off turns 🎤 off with it (#4025).
        await button.click()
        await page.wait_for_timeout(300)
        off = await page.evaluate(
            "[__closed, document.documentElement.classList.contains('voice-on')]"
        )
        await browser.close()

    assert hidden["closed"] == 0 and hidden["mode"] == "listening"
    assert "can’t speak in background" in no_speak["status"] and no_speak["closed"] == 0
    assert no_speak["mode"] == "resting"
    assert "can’t speak in background" in cut_off["hidden"]["status"]
    assert "tab stopped in background" in cut_off["frozen"]["status"]
    assert replayed == [2, "speaking"] and len(sent) == 1 and "had not heard" in sent[0]
    assert "which was: “Reply frozen.”." in sent[0]
    assert before_off == 0 and off[0] > 0 and off[1] is False


@pytest.mark.browser
@pytest.mark.parametrize(
    "kind",
    ["question", "mcp_form", "secret", "mic", "jarvis", "finnish", "refreshed", "midway",
     "mic_midway", "named", "free", "closed", "multi", "twins", "closed_form"])
async def test_voice_mode_answers_a_question_box_by_number(tmp_path, monkeypatch, kind):
    """A question box is read with numbered options, "option two" ticks the second,
    and the box's own Submit sends it through the real route. An English box is read
    with the English voice even for an owner who speaks only Finnish (#3572). A tap on 🎤 alone, in
    Tap mode with 🎧 off, answers a box already open rather than sending a chat
    message (#3540 review). In Hey Jarvis mode, on before the box arrives, words
    without the name are let go of and "Hey Jarvis" plus the answer answers it (the
    owner's decision on #3540). A box brought in by the page's own refresh, which a
    reconnected stream does not re-send, is asked too, and one swapped in again
    between two questions keeps the answer already given (#3799). An answer Whisper
    doubted picks nothing and is asked for again (#3817). With 🎧 off, a tap that ends
    the first answer of two turns 🎤 off, and the second question rests on "tap 🎤 to
    answer" until the next tap answers it (#4201 review). An option's own words pick it,
    and other words pick nothing: they are sent marked, and reach the agent as no
    choice (#4927), even from a box that takes no typed answer; an MCP form's options
    are data for a server, so there they are asked for again. A multi-select takes
    several names joined by "and"; words that name two options alike pick neither
    (#4927 review)."""
    from dataclasses import replace

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _question_interaction

    from agentdeck.models import Capability, InjectResult
    from agentdeck.providers import PROVIDERS

    app = _host_voice_app(tmp_path)
    if kind == "finnish":
        app.state.templates.env.globals["speech_language"] = "fi"
    session = app.state.app_state.sessions["codex:test:sid"]
    session.capabilities = frozenset(
        {Capability.TRANSCRIPT, Capability.INJECT, Capability.INTERACT}
    )
    # A Codex MCP form asks through the same box and Submit.
    question = _question_interaction(
        "tok-1", "Database", "Which database should we use?", "Postgres", "SQLite")
    if kind == "secret":
        # A secret choice: options only, so no password field gives it away (#3401 review).
        secret = replace(question.questions[0], secret=True, allow_other=False)
        box = {"pending": replace(question, questions=(secret,))}
    elif kind in ("closed", "multi", "closed_form"):
        closed = replace(question.questions[0], allow_other=False, multiselect=kind == "multi")
        form_kind = "mcp_form" if kind == "closed_form" else "question"
        box = {"pending": replace(question, kind=form_kind, questions=(closed,))}
    elif kind == "twins":
        box = {"pending": _question_interaction(
            "tok-1", "Database", "Which database should we use?", "C++", "C#")}
    elif kind in ("midway", "mic_midway"):
        second = _question_interaction("tok-1", "Cache", "Which cache?", "Redis", "None")
        box = {"pending": replace(question, questions=question.questions + second.questions)}
    else:
        box = {"pending": replace(question, kind="mcp_form" if kind == "mcp_form" else "question")}
    captured = {}

    async def answer_interaction(account, session, interaction_id, *, answers, decision):
        captured.update(answers=answers, decision=decision)
        box["pending"] = None
        return InjectResult(True)

    provider = PROVIDERS["codex"]
    monkeypatch.setattr(provider, "pending_interaction", lambda account, session: box["pending"])
    monkeypatch.setattr(provider, "answer_interaction", answer_interaction)

    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        sent = []

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(status=202, body='<div id="inject-result"></div>',
                                content_type="text/html")

        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.wait_for_selector("#pending-interaction form[data-interaction-kind]",
                                     timeout=10000)
        if kind in ("mic", "mic_midway"):
            await page.locator("form.inject-form [data-voice-mic]").click()
        elif kind == "jarvis":
            # The box arrives once Hey Jarvis is already waiting, as the stream swaps it in.
            await page.evaluate("""() => { const slot = document.getElementById(
                'pending-interaction-slot');
                window.__box = slot.innerHTML; slot.innerHTML = ''; }""")
            await page.locator("form.inject-form [data-voice-button]").click()
            await _pick(page, "jarvis")
            await wait_until(page, "it waits for Hey Jarvis",
                             f"() => ({_VOICE_STATE})() === 'waiting'", timeout=8000)
            await page.evaluate("""() => { const slot = document.getElementById(
                'pending-interaction-slot'); slot.innerHTML = __box; htmx.process(slot);
                slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true })); }""")
            await _until(page, "the question was read",
                         lambda: "Option 2, SQLite." in " ".join(host.said))
            await wait_until(page, "it waits for Hey Jarvis to answer",
                             f"() => ({_VOICE_STATE})() === 'waiting'", timeout=8000)
            await host.hear("option two")
            await page.wait_for_timeout(1500)
            unwoken = [captured.copy(), await page.locator("#pending-interaction form").count()]
            # A doubted answer picks nothing and is asked for again (#3817).
            host.doubted.add("Hey Jarvis, option one")
            await host.hear("Hey Jarvis, option one")
            # In Hey Jarvis mode the answer again takes the name too, as any answer.
            await _until(page, "it asked again", lambda: "Please say it again." in host.said[-1])
            await wait_until(page, "it waits for the answer again",
                             f"() => ({_VOICE_STATE})() === 'waiting'", timeout=8000)
            await host.hear("Hey Jarvis, option two")
        elif kind == "refreshed":
            await page.evaluate("""() => {
                document.getElementById('pending-interaction-slot').innerHTML = ''; }""")
            await _voice_on(page)
            await wait_until(page, "it listens with no box", _LISTENING)
            await page.evaluate("""() => htmx.ajax('GET',
                '/partials/sessions/codex:test:sid/interaction?known_interaction_id=',
                { target: '#pending-interaction-slot', swap: 'innerHTML' })""")
            await _until(page, "the refreshed question was read",
                         lambda: "Option 2, SQLite." in " ".join(host.said))
        else:
            await _voice_on(page)
        if kind == "secret":
            await _until(page, "it sent the person to the screen",
                         lambda: "Answer on screen" in " ".join(host.said))
            asked = " ".join(host.said)
            still_open = await page.locator("#pending-interaction form").count()
            await browser.close()
            assert "Which database" not in asked and "SQLite" not in asked
            assert still_open == 1 and captured == {}
            return
        if kind != "jarvis":
            await wait_until(page, "it listens for the answer", _LISTENING)
        asked = " ".join(host.said)
        read_in = [
            lang
            for text, lang in zip(host.said, host.languages, strict=True)
            if "SQLite" in text
        ]
        if kind == "question":
            # A doubted answer picks nothing and is asked for again (#3817).
            host.doubted.add("option one")
            await host.hear("option one")
            await _until(page, "it asked again", lambda: "Please say it again." in host.said[-1])
            await wait_until(page, "it listens for the answer again", _LISTENING)
        if kind == "mic_midway":
            mic = page.locator("form.inject-form [data-voice-mic]")
            host.wait = asyncio.Event()
            await host.hear("option two")
            await mic.click()
            host.wait.set()
            host.wait = None
            status = page.locator(".voice-control .speech-status")
            await wait_until(page, "the second question rests until a tap",
                             """() => document.querySelector('.voice-control .speech-status')
                                 .textContent === 'Answer on screen · tap 🎤 to answer'""",
                             timeout=8000)
            rested = [await status.text_content(),
                      await page.locator("#pending-interaction form").count()]
            await mic.click()
            await wait_until(page, "a tap listens for the second answer", _LISTENING)
            await host.hear("option one")
        elif kind != "jarvis":
            if kind == "free":
                # An option ticked before the words is not sent beside them (#4927 review).
                await page.locator("#pending-interaction input[value='Postgres']").check()
            await host.hear({"named": "SQLite", "free": "What do you think",
                             "closed": "What do you think", "multi": "Postgres and SQLite",
                             "closed_form": "What do you think",
                             "twins": "C"}.get(kind, "option two"))
        if kind == "midway":
            # The same box swapped in again while the second question is asked.
            await _until(page, "the second question was read",
                         lambda: "Which cache?" in " ".join(host.said))
            await page.evaluate("""() => htmx.ajax('GET',
                '/partials/sessions/codex:test:sid/interaction?known_interaction_id=',
                { target: '#pending-interaction-slot', swap: 'innerHTML' })""")
            await wait_until(page, "it listens for the second answer", _LISTENING)
            await host.hear("option one")
        if kind == "closed_form":
            # An MCP form's options are data: words that pick none are asked again.
            await _until(page, "it asked for a number",
                         lambda: "Please say an option number." in host.said[-1])
            await wait_until(page, "it listens again", _LISTENING)
            await host.hear("option two")
        await wait_until(page, "the answer reached the route",
                         "() => !document.querySelector('#pending-interaction form')",
                         timeout=8000)
        if kind == "question":
            # The box answered, what the agent says next is read as ever (#6347 review).
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + "(['idle', '🔊 SQLite it is.'])")
            await _until(page, "the reply after the box is read",
                         lambda: "SQLite it is." in host.said, timeout_ms=9000)
        await browser.close()

    if kind == "jarvis":
        assert unwoken == [{}, 1] and sent == []
    if kind == "mic_midway":
        assert rested == ["Answer on screen · tap 🎤 to answer", 1]
    if kind in ("mic", "mic_midway"):
        assert asked == "" and sent == []
    elif kind == "twins":
        assert "Option 1, C++." in asked or "Option 1, C" in asked
    else:
        assert "Which database should we use?" in asked
        assert "Option 1, Postgres." in asked and "Option 2, SQLite." in asked
    if kind == "finnish":
        assert read_in == ["en"]
    # While 🎧 reads aloud a question's last answer asks for a spoken reply (#3876).
    from agentdeck.voice_mode import ANSWER_LINE, ANSWER_LINE_FI

    line = {"mic": "", "mic_midway": "", "mcp_form": "", "closed_form": "",
            "finnish": f"\n\n{ANSWER_LINE_FI}"}.get(kind, f"\n\n{ANSWER_LINE}")
    if kind in ("midway", "mic_midway"):
        assert captured == {"answers": {"database": ["SQLite"], "cache": [f"Redis{line}"]},
                            "decision": "accept"}
        return
    if kind in ("free", "closed", "twins"):
        from agentdeck.voice_mode import free_answer

        said = free_answer("C" if kind == "twins" else "What do you think")
        assert captured == {"answers": {"database": [f"{said}{line}"]}, "decision": "accept"}
        return
    if kind == "multi":
        assert captured == {"answers": {"database": ["Postgres", f"SQLite{line}"]},
                            "decision": "accept"}
        return
    assert captured == {"answers": {"database": [f"SQLite{line}"]}, "decision": "accept"}


@pytest.mark.browser
async def test_a_resume_only_headphones_tap_never_turns_reading_off(tmp_path):
    """A 🎧 marked `data-voice-resume-only` starts voice mode and resumes it, but a tap
    while it listens or reads a reply leaves reading on and the reply going, where a
    plain 🎧 would turn reading off or hush the reply."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        await page.evaluate("document.querySelector('form.inject-form [data-voice-button]')"
                            ".setAttribute('data-voice-resume-only', '')")
        await _voice_on(page)
        await wait_until(page, "voice mode listens", _LISTENING)
        await button.click()
        await page.wait_for_timeout(300)
        tapped = [await button.get_attribute("aria-pressed"), await page.evaluate(
            "() => document.documentElement.classList.contains('voice-on')")]
        # A reply being read goes on through a tap.
        _host.hold = 5
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 The oven is off.'])")
        speaking = f"() => ({_VOICE_STATE})() === 'speaking'"
        await wait_until(page, "it reads the reply", speaking, timeout=8000)
        await button.click()
        await page.wait_for_timeout(500)
        while_read = [await page.evaluate(f"({_VOICE_STATE})()"),
                      await button.get_attribute("aria-pressed")]
        await browser.close()

    assert tapped == ["true", True]
    assert while_read == ["speaking", "true"]


@pytest.mark.browser
async def test_a_question_is_listened_to_before_the_next_reply_is_read(tmp_path):
    """#6347: replies that landed while a question was read followed it at once, for minutes,
    and the microphone never opened. After a question it listens first. Unanswered, what waits
    is read then; answered, the agent is told it went unheard and it is not read."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        sent = []

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        waits = f"() => ({_VOICE_STATE})() === 'waiting'"

        async def turns(first, *landing, running=False):
            """`first` is read, and `landing` are ended turns that land meanwhile."""
            host.hold = 1.5
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + f"(['idle', '🔊 {first}'])")
            await _until(page, "the first is being read", lambda: first in host.said)
            for reply in landing:
                await page.evaluate(_DECK_ROW)
                await page.evaluate(_TURN + "(['thinking', null])")
                await page.evaluate(_TURN + f"(['idle', '🔊 {reply}'])")
            if running:
                await page.evaluate(_DECK_ROW)
                await page.evaluate(_TURN + "(['thinking', null])")
            host.hold = False

        await page.evaluate("""() => document.querySelector('.voice-control')
            .setAttribute('data-voice-idle-seconds', 3)""")
        await _pick(page, "after")
        await wait_until(page, "it waits for the name", waits, timeout=8000)

        # Nobody answers (A1, A2): it listens first, also with a turn running already.
        unanswered = []
        for name, running in (("one", False), ("two", True)):
            await turns(f"Shall I ship {name}?", f"News {name}.", running=running)
            await wait_until(page, "it listens after the question", _LISTENING, timeout=8000)
            unanswered.append(f"News {name}." in host.said)
            await _until(page, "the news is read afterwards",
                         lambda name=name: f"News {name}." in host.said, timeout_ms=9000)
            await page.evaluate(_TURN + "(['idle', null])")
            await wait_until(page, "it waits again", waits, timeout=12000)

        # Answered (A3): sent once, saying what was heard last, and the news is not read.
        await turns("Shall I delete it?", "Late news.")
        await wait_until(page, "it listens after the question", _LISTENING, timeout=8000)
        await host.hear("yes delete it from staging please")
        await _until(page, "the answer was sent", lambda: sent)
        await page.wait_for_timeout(4000)
        answered = "Late news." in host.said

        # Nothing asked (A4): the next one follows at once.
        await wait_until(page, "it waits after the send", waits, timeout=8000)
        await turns("It is deleted.", "More news.")
        await _until(page, "the next is read at once", lambda: "More news." in host.said,
                     timeout_ms=3000)
        await browser.close()

    assert unanswered == [False, False]
    assert not answered and len(sent) == 1
    assert "Shall I delete it?" in sent[0]


@pytest.mark.browser
async def test_after_replies_listens_by_itself_once_the_agent_has_spoken(tmp_path):
    """After replies (#5628), which took the place of Always: 🎤 waits for "Hey Jarvis"
    with the microphone open, and listens by itself for a short while once a reply was
    read, also when a new turn already runs. Words begun in time are heard out and sent
    once. A 🔊 note opens nothing before its turn ends (#3456). Each start beeps high and
    each end low, words let go of beep high again, and the voice log has a row of each.
    🎧 stopping a reading does not open it. A question box does. The mode rides along on
    a reload."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url, scripts=(_TONES,))
        sent, errors, rows, beeps = [], [], [], {}
        page.on("pageerror", lambda error: errors.append(str(error)))

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        def seen(request):
            if request.url.endswith("/api/voice/sent"):
                rows.extend(json.loads(request.post_data or "{}").get("press") or [])

        page.on("request", seen)
        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-voice-mic]")
        headphones = page.locator("[data-voice-button]")
        # How many microphone streams record now, and voice mode's state.
        state = f"""() => [window.__streams.filter((s) => s.active).length,
            ({_VOICE_STATE})()]"""
        waits = f"() => ({_VOICE_STATE})() === 'waiting'"

        async def turn(*parts):
            await page.evaluate(_TURN + f"({json.dumps(list(parts))})")

        async def heard_as(name):
            """The beeps since the last call, high (880), low (330) and sent (660)."""
            beeps[name] = await page.evaluate(
                "window.__tones.splice(0).filter((f) => [880, 330, 660].includes(f))")

        async def note_stopped(note, reply, *, hang=False):
            """🎧 stops `reply`, after `note` was heard in full."""
            await turn("thinking", None)
            if note:
                await turn("thinking", f"🔊 {note}")
                await _until(page, "the note is asked for", lambda: note in host.said)
                await wait_until(page, "the note was read", waits, timeout=8000)
            host.hang, host.hold = hang, True
            await turn("idle", f"🔊 {reply}")
            await _until(page, "the reply is asked for", lambda: reply in host.said)
            await page.wait_for_timeout(500)
            await headphones.click()
            host.hang = host.hold = False
            await page.wait_for_timeout(500)
            return await page.evaluate(state)

        # Picked with 🎧 off, it turns 🎧 on and waits for the name (A1).
        await page.evaluate("""() => document.querySelector('.voice-control')
            .setAttribute('data-voice-idle-seconds', 3)""")
        await _pick(page, "after")
        await wait_until(page, "it waits for the name", waits, timeout=8000)
        picked = [await page.evaluate(state), host.said[:],
                  await headphones.get_attribute("aria-pressed")]
        # Another mode picked while it only waits ended no listening: no beep (B3).
        await page.evaluate("window.__tones.length = 0")
        for mode in ("jarvis", "after"):
            await _pick(page, mode)
            await wait_until(page, "it waits on in that mode", waits)
        await heard_as("modes picked")

        # A note in the middle of the turn opens nothing (A5); the reply read at its end
        # does (A2), and with no words it waits for the name again (A3).
        await page.evaluate("window.__tones.length = 0")
        await turn("thinking", None)
        await turn("thinking", "🔊 Checking the logs.")
        await _until(page, "the note was read", lambda: "Checking the logs." in host.said)
        await page.wait_for_timeout(1200)
        after_note = await page.evaluate(state)
        await heard_as("a note")
        await turn("idle", "🔊 Logs are clean.")
        await wait_until(page, "it listens after the reply", _LISTENING, timeout=8000)
        await wait_until(page, "no words: it waits", waits, timeout=8000)
        after_spell = await page.evaluate(state)
        await heard_as("a reply, no words")
        await host.hear("Hey Jarvis")
        await wait_until(page, "the name listens", _LISTENING, timeout=8000)
        await heard_as("the name")
        await mic.click()
        await wait_until(page, "a tap ends it", waits)
        await heard_as("a tap")

        # Words begun in the short while and running past it are sent, once (A4).
        await turn("thinking", None)
        await turn("idle", "🔊 Shall I deploy it?")
        await wait_until(page, "it listens for the answer", _LISTENING, timeout=8000)
        await page.wait_for_timeout(1200)
        await host.hear("yes deploy it to staging please", ms=2000)
        await _until(page, "it was sent", lambda: sent)
        await turn("thinking", None)
        await wait_until(page, "it waits while the agent works", waits)
        await heard_as("words sent")

        # The turn's note was its only reply: it listens once the turn ends (A6).
        await turn("thinking", "🔊 Deployed.")
        await _until(page, "the note was read", lambda: "Deployed." in host.said)
        await wait_until(page, "still only waits", waits)
        await turn("idle", None)
        await wait_until(page, "it listens at the turn's end", _LISTENING, timeout=12000)
        await wait_until(page, "it waits again", waits, timeout=8000)

        # A new turn starts while the reply is read: it listens all the same (B1).
        # Read as a turn's note while it still showed as running, and after its end.
        for reply in ("🔊 Merged and live.", "Merged and live again."):
            await wait_until(page, "it waits before the next turn", waits, timeout=8000)
            host.hold = 2
            await turn("thinking", None)
            await turn("idle", reply)
            await wait_until(page, "it reads", f"() => ({_VOICE_STATE})() === 'speaking'",
                             timeout=8000)
            host.hold = False
            await turn("thinking", None)
            await wait_until(page, "it listens though a turn runs", _LISTENING, timeout=8000)

        # Cut off by the page stopping, it still listens, the new turn running (A11).
        await page.evaluate(
            "for (const n of ['freeze', 'resume']) document.dispatchEvent(new Event(n))")
        await wait_until(page, "it pauses", f"() => ({_VOICE_STATE})() === 'resting'")
        await headphones.click()
        await wait_until(page, "it listens for what is owed", _LISTENING)

        # Words let go of beep again and leave the whole time, at most twice (B5): another
        # voice's and the name alone, also as "H. Harvis." and not sent (B6), count together.
        await heard_as("before words let go of")
        for words in ("", "H. Harvis.", "", "H. Harvis."):
            host.other_voice = not words
            await host.hear(words)
            # Asked early, the phrase itself ends a moment later.
            await page.wait_for_timeout(700)
        host.other_voice = False
        await wait_until(page, "it waits after that", waits, timeout=8000)
        await heard_as("words let go of")

        # A tap over a reading listens for one message (A7), and the mode goes on.
        host.hold = True
        await turn("idle", "🔊 A long story.")
        await wait_until(page, "it reads", f"() => ({_VOICE_STATE})() === 'speaking'",
                         timeout=8000)
        host.hold = False
        await mic.click()
        await wait_until(page, "a tap over the reading listens", _LISTENING)
        await host.hear("skip that")
        await _until(page, "the second message went", lambda: len(sent) == 2)
        await wait_until(page, "it waits after the send", waits, timeout=8000)

        # Taken as noise by the fast agent after the "heard" beep: the high beep as it
        # listens once more, and the low one when it does not (B3).
        async def noise(route):
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"say": "", "relay": None}))

        await page.route("**/api/voice/heard", noise)
        await mic.click()
        await wait_until(page, "a tap listens", _LISTENING)
        await heard_as("before noise")
        for name in ("noise", "noise again"):
            await host.hear("mumble in the room")
            await wait_until(page, "the noise was told of by ear",
                             "() => window.__tones.filter((f) => [880, 330].includes(f)).length",
                             timeout=8000)
            await heard_as(name)
        await page.unroute("**/api/voice/heard")
        await wait_until(page, "it waits after noise", waits, timeout=8000)

        # 🎧 stops a reading, and it only waits (B9): the reply after a note heard in
        # full, one whose sound is still being made, and one that plays.
        stopped = [await note_stopped("A full note.", "Half said after a note."),
                   await note_stopped("", "Not made yet.", hang=True),
                   await note_stopped("", "Half said.")]

        # A question box is listened to once read, then waits for the name or a tap (A8).
        box = """(id) => {
            const slot = document.getElementById('pending-interaction-slot');
            slot.innerHTML = '<div id="pending-interaction"><h2>Pick</h2>'
              + '<form data-interaction-kind="question">'
              + '<input type="hidden" name="interaction_id" value="' + id + '">'
              + '<fieldset><p class="interaction-prompt">Which one?</p>'
              + '<p class="interaction-prompt interaction-context">Nine errors.</p>'
              + '<label><input type="radio" name="a" value="Bravo"><strong>Bravo</strong>'
              + '</label></fieldset></form></div>';
            slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true })); }"""
        host.hold = True
        await page.evaluate(box, "q-5628")
        await _until(page, "the box and its context are read (#5755)", lambda: all(
            any(part in line for line in host.said) for part in ("Which one?", "Nine errors.")))
        await page.wait_for_timeout(500)
        await headphones.click()
        await page.wait_for_timeout(500)
        box_stopped = await page.evaluate(state)
        host.hold = False
        # A box that goes away just after the listening began: the low beep all the same.
        await page.evaluate("window.__tones.length = 0")
        await page.evaluate(box, "q-5628-gone")
        await wait_until(page, "it listens for an answer", _LISTENING, timeout=8000)
        await page.evaluate("""() => {
            const slot = document.getElementById('pending-interaction-slot');
            slot.innerHTML = '';
            slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true })); }""")
        await wait_until(page, "the box went away: it waits", waits, timeout=2500)
        await heard_as("a box gone")
        await page.evaluate(box, "q-5628-b")
        await wait_until(page, "it listens for the box's answer", _LISTENING, timeout=8000)
        await wait_until(page, "no answer: it waits", waits, timeout=8000)
        await host.hear("Hey Jarvis, Bravo")
        await wait_until(page, "the box's answer is picked", """() => !!document
            .querySelector('#pending-interaction-slot input[value="Bravo"]:checked')""",
                         timeout=8000)

        # 🎤 tapped for an answer that picked nothing, and 🎧 stops the retry: it waits,
        # the earlier tap being spent (B9). 🎤 turned off while it waited gave no beep (B3).
        await wait_until(page, "it waits after the answer", waits, timeout=8000)
        await page.evaluate("window.__tones.length = 0")
        await _pick(page, "off")
        await heard_as("off while waiting")
        await page.evaluate(box.replace('kind="question"', 'kind="mcp_form"'), "q-5628-c")
        await wait_until(page, "it rests on the box", f"() => ({_VOICE_STATE})() === 'resting'",
                         timeout=8000)
        await mic.click()
        await wait_until(page, "a tap listens for the answer", _LISTENING)
        asked = len(host.said)
        host.hold = True
        await host.hear("zebra crossing")
        await _until(page, "it asks again", lambda: len(host.said) > asked)
        await page.wait_for_timeout(500)
        await headphones.click()
        await page.wait_for_timeout(500)
        retry_stopped = await page.evaluate(state)
        host.hold = False
        await _pick(page, "after")

        # A reload keeps the mode (A9).
        await page.reload()
        await wait_until(page, "the mode came back", waits, timeout=8000)
        reloaded = await page.evaluate(state)
        await turn("thinking", None)
        await turn("idle", "🔊 Still here.")
        await wait_until(page, "it listens after the reload's reply", _LISTENING, timeout=8000)
        kept_rows = [row["what"] for row in rows if row.get("source") == "mic"]
        facts = next(row for row in rows if row.get("source") == "mic")

        # A microphone slow to open: the high beep, and the silence, wait for it (B2).
        await _pick(page, "off")
        await page.evaluate("""() => {
            const media = navigator.mediaDevices, open = media.getUserMedia;
            media.getUserMedia = (c) => new Promise((done) => {
              window.__openMic = () => done(open.call(media, c)); }); }""")
        await heard_as("before a slow microphone")
        await mic.click()
        await wait_until(page, "it asks for the microphone", "() => !!window.__openMic")
        await page.wait_for_timeout(3600)
        slow = [await page.evaluate(f"({_VOICE_STATE})()")]
        await heard_as("a slow microphone, closed")
        await page.evaluate("window.__openMic()")
        await page.wait_for_timeout(1000)
        slow.append(await page.evaluate(f"({_VOICE_STATE})()"))
        await heard_as("a slow microphone, open")

        # The microphone refused ends voice mode and says so (A10).
        await _pick(page, "off")
        await page.evaluate("""() => { navigator.mediaDevices.getUserMedia =
            () => Promise.reject(new DOMException('no', 'NotAllowedError')); }""")
        await _pick(page, "after")
        await wait_until(page, "it says the microphone is blocked",
                         f"() => {_BUBBLE} === 'Microphone blocked'", timeout=8000)
        await browser.close()

    assert errors == []
    assert picked == [[1, "waiting"], ["Voice mode on."], "true"]
    assert after_note == after_spell == [1, "waiting"]
    assert beeps["a note"] == []
    assert beeps["a reply, no words"] == [880, 330]
    assert beeps["the name"] == [880]
    assert beeps["a tap"] == [330]
    assert beeps["words sent"] == [880, 660]
    assert beeps["modes picked"] == beeps["off while waiting"] == []
    assert beeps["words let go of"] == [880, 880, 330]
    assert beeps["noise"] == [660, 880] and beeps["noise again"] == [660, 330]
    assert beeps["a box gone"] == [880, 330]
    assert len(sent) == 2 and "staging" in sent[0]
    assert stopped == [[1, "waiting"]] * 3 and box_stopped == [1, "waiting"]
    assert retry_stopped == [1, "waiting"]
    assert reloaded == [1, "waiting"] and slow == ["listening"] * 2
    assert beeps["a slow microphone, closed"] == []
    assert beeps["a slow microphone, open"] == [880]
    assert {"880 Hz · listening started: 🎤 tapped", "330 Hz · no words: listening ended",
            "880 Hz · words let go of, listening on",
            "660 Hz · words heard", "660 Hz · question answer accepted",
            "330 Hz · not sent: taken as noise"} <= set(kept_rows)
    assert facts["audio"] == "sound running" and facts["route"] == "no headset"


@pytest.mark.browser
async def test_voice_mode_keeps_typing_and_stops_dictation(tmp_path):
    """🎤 listens once tapped in After replies (#5628);
    words typed while it listens stay in the draft (#3401 review); opening another
    chat in place lets go of this chat's microphone and starts voice mode again there,
    as it was (#3548), while a navigation that leaves this chat in place (the desktop
    front page mounting beside it, #3408) leaves it alone; a full page load starts it
    again too, both without saying "Voice mode on." again (#4007), and once tapped off,
    the next chat opened starts with it off. Asked to, it goes back to the deck chat,
    and the deck chat moves it on once its reply was read, naming the chat it arrives
    in (#3816). 🎤 on alone is not taken to another chat (#4051)."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        sent = []

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").click()
        await _until(page, "it said it is on", lambda: host.said)
        await _listen_on(page)
        await wait_until(page, "voice mode listens", _LISTENING)
        said = host.said[:]

        box = page.locator("#inject-message")
        await host.hear("fix the")
        await wait_until(page, "the words are in the draft",
                         "() => document.querySelector('#inject-message').value === 'fix the'")
        await box.press("End")
        await box.type(" login")
        await host.hear("bug")
        await wait_until(page, "the next words follow what was typed",
                         "() => document.querySelector('#inject-message').value"
                         " === 'fix the login bug'")
        await _until(page, "it was sent", lambda: sent)

        await page.evaluate(
            "document.dispatchEvent(new CustomEvent('agentdeck:session-navigation'))")
        kept = await page.locator("[data-voice-button]").get_attribute("aria-pressed")
        other_chat = """() => { window.__left = window.__mic;
            document.querySelector('.transcript').dataset.sessionKey = 'codex:test:other';
            document.dispatchEvent(new CustomEvent('agentdeck:session-navigation')); }"""
        await page.evaluate(other_chat)
        await wait_until(page, "voice mode listens in the chat opened", _LISTENING)
        navigated = await page.evaluate(
            """() => [document.querySelector('[data-voice-button]').getAttribute('aria-pressed'),
                      __left.stream.getTracks().map((t) => t.readyState), __mic !== __left]""")
        # A full load: 🎧 is on again.
        await page.reload()
        await wait_until(page, "it listens after the reload", _LISTENING)
        reloaded = await page.locator("[data-voice-button]").get_attribute("aria-pressed")
        said_on_arrival = host.said.count("Voice mode on.")

        # The way back to the deck chat (#3816): the fast agent's jump sends nothing and
        # opens the deck chat in place, where voice mode names it instead of "on".
        async def back_route(route):
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"say": "", "relay": None, "jump": {"path": "/chats/deck", "title": "Deck chat"}}))

        await page.route("**/api/voice/heard", back_route)
        await page.evaluate("""() => { window.__opened = [];
            AgentDeckSessionNavigation.open = (path) => { __opened.push(path);
              document.querySelector('.transcript').dataset.sessionKey =
                'codex:test:' + path.split('/').pop();
              document.dispatchEvent(new CustomEvent('agentdeck:session-navigation')); }; }""")
        await host.hear("take me back to the deck chat")
        await _until(page, "it named the chat it arrived in",
                     lambda: "Now in: Deck chat." in host.said)
        went_back = [await page.evaluate("__opened"), len(sent)]
        await page.unroute("**/api/voice/heard")
        # The deck chat's jump onward, made mid-turn: the page moves only once the turn's
        # reply was read, so that is heard first.
        await wait_until(page, "it listens in the deck chat", _LISTENING)
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate("""() => { const slot = document.getElementById('chat-jump-slot');
            slot.innerHTML = '<span data-chat-jump=\\'{"id": "j1", "path": "/chats/bug",'
              + ' "title": "🐞 The login bug"}\\'></span>';
            slot.dispatchEvent(new CustomEvent('htmx:sseMessage', {bubbles: true})); }""")
        await page.wait_for_timeout(300)
        waited = await page.evaluate("__opened.length")
        await page.evaluate(_TURN + "(['idle', '🔊 Taking you to the login bug.'])")
        await _until(page, "it named the chat it jumped to",
                     lambda: "Now in: The login bug." in host.said)
        heard_first = host.said[-2:]
        said_after_jumps = host.said.count("Voice mode on.")
        went_on = await page.evaluate("__opened")
        await wait_until(page, "it listens in the chat jumped to", _LISTENING)
        await page.locator("form.inject-form [data-voice-button]").click()
        await _pick(page, "off")
        await page.evaluate(other_chat)
        await page.wait_for_timeout(300)
        tapped_off = [await page.locator("[data-voice-button]").get_attribute("aria-pressed"),
                      await page.evaluate(
                          "() => document.documentElement.classList.contains('voice-on')")]

        # 🎤 alone, used like dictation (#4051): any other chat opens with it off and
        # the tab's carry forgotten.
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.evaluate("() => clearInterval(window.__tapsOn)")
        await page.locator("form.inject-form [data-voice-mic]").click()
        await wait_until(page, "🎤 alone listens", _LISTENING)
        await page.evaluate("() => { window.__left = window.__mic; }")
        quiet = """() => [document.documentElement.classList.contains('voice-on'),
            document.querySelector('[data-voice-mic]').hasAttribute('data-voice-hears'),
            __left.stream.getTracks().map((t) => t.readyState), __mic === __left,
            sessionStorage.getItem('agentdeck.voiceCarry'),
            sessionStorage.getItem('agentdeck.voiceArrive')]"""
        await page.evaluate(other_chat)
        await page.wait_for_timeout(300)
        mic_only = await page.evaluate(quiet)
        # Nor does a move asked for by voice carry 🎤 alone (the owner's choice on #4051).
        await page.locator("form.inject-form [data-voice-mic]").click()
        await wait_until(page, "🎤 alone listens in the other chat", _LISTENING)
        await page.route("**/api/voice/heard", back_route)
        await page.evaluate("""() => { window.__opened = []; window.__left = window.__mic;
            AgentDeckSessionNavigation.open = (path) => { __opened.push(path);
              document.querySelector('.transcript').dataset.sessionKey =
                'codex:test:' + path.split('/').pop();
              document.dispatchEvent(new CustomEvent('agentdeck:session-navigation')); }; }""")
        await host.hear("take me back to the deck chat")
        await wait_until(page, "it went to the deck chat", "() => __opened.length === 1")
        await page.wait_for_timeout(300)
        jumped_mic_only = [await page.evaluate("__opened"), await page.evaluate(quiet)]
        await browser.close()

    assert said == ["Voice mode on."]
    assert len(sent) == 1
    assert "fix+the+login+bug" in sent[0] or "fix the login bug" in sent[0]
    assert kept == "true"
    assert navigated == ["true", ["ended"], True]
    assert said_on_arrival == 1
    assert said_after_jumps == 1
    assert reloaded == "true"
    assert went_back == [["/chats/deck"], 1]
    assert went_on == ["/chats/deck", "/chats/bug"] and waited == 1
    assert heard_first == ["Taking you to the login bug.", "Now in: The login bug."]
    assert tapped_off == ["false", False]
    assert mic_only == [False, False, ["ended"], True, None, None]
    assert jumped_mic_only == [["/chats/deck"], [False, False, ["ended"], True, None, None]]


async def _diff_back_and_close(page):
    """Open the chat's diff pane and close it by Back, then again by its ×: both close it,
    and the deck voice frame claims neither step (it would stop the pane's own listener
    where capture listeners run first)."""
    await page.evaluate("""() => { if (!window.__claimed) window.addEventListener('popstate',
        (e) => window.__claimed.push(window.AgentDeckDeckVoiceHold.claims(e)));
        window.__claimed = []; }""")
    seen = []
    for how in ("back", "close"):
        await page.locator("[data-session-diff-open]").click()
        await page.wait_for_function("document.body.classList.contains('diff-open')")
        if how == "back":
            await page.go_back()
        else:
            await page.locator("#session-diff [data-session-diff-close]").first.click()
        await page.wait_for_timeout(300)
        seen.append(await page.evaluate("document.body.classList.contains('diff-open')"))
    return seen + [await page.evaluate("window.__claimed")]


@pytest.mark.browser
async def test_the_conversation_stays_on_the_deck_chat_while_another_page_is_open_over_it(tmp_path):
    """"Stay on deck chat" in the deck chat's 🎤 menu (#4959): with it ticked, a jump the
    deck chat asks for, or a link tapped there, opens over the deck chat in a frame, where
    voice mode never starts; the deck chat's conversation (#6348) keeps listening, and what is
    heard still goes to it. Back or × closes the frame and leaves it as it was; "Talk here"
    opens the framed chat in the deck chat's place, and voice mode carries on into it (#3548)."""
    from dataclasses import replace

    from conftest import async_playwright, wait_until
    from test_inject import _live_server
    from test_voice_talk_page import _Line

    from agentdeck import meta_chat

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    state = app.state.app_state
    state.update_session(replace(state.sessions["codex:test:sid"], key="codex:test:other",
                                 session_id="other"))
    app.state.db.record_deck_chat_start("deck-token", meta_chat.FIRST)
    state.budget_db.record_session_token("deck-token", "codex:test:sid")
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        line = _Line(page)
        await line.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-voice-mic]")
        hold = page.locator("form.inject-form [data-deck-voice-hold]")
        unticked = await hold.get_attribute("aria-checked")
        # The deck chat's diff pane closes by Back and by its × with the option off.
        diff_off = await _diff_back_and_close(page)
        await page.locator("form.inject-form [data-voice-button]").click()
        await wait_until(page, "the conversation listens", _LISTENING)
        await _hold(page, mic)
        await hold.click()
        ticked = [await hold.get_attribute("aria-checked"), await hold.is_visible(),
                  await page.evaluate("localStorage.getItem('agentdeck:deck-voice-hold')")]

        jump = """(n) => { const slot = document.getElementById('chat-jump-slot');
            slot.innerHTML = '<span data-chat-jump=\\'{"id": "j' + n + '",'
              + ' "path": "/sessions/codex:test:other", "title": "Other"}\\'></span>';
            slot.dispatchEvent(new CustomEvent('htmx:sseMessage', {bubbles: true})); }"""
        await page.evaluate("window.__deckMic = window.__mic")
        await page.evaluate(jump, 1)
        frame_el = page.locator("[data-deck-voice-frame] iframe")
        await frame_el.wait_for()
        frame = await (await frame_el.element_handle()).content_frame()
        # The class, not a fixed wait: a new frame is an empty page first, which counts as
        # loaded, and a slow one stays so for a while (#6360).
        await wait_until(frame, "the framed chat knows the deck chat above listens",
                         "() => document.documentElement.classList.contains('voice-held-above')")
        framed = [
            await frame_el.get_attribute("src"),
            await frame.evaluate("""() => [
                document.documentElement.classList.contains('voice-held-above'),
                document.documentElement.classList.contains('voice-on'),
                getComputedStyle(document.querySelector('.voice-control')).display]"""),
            await page.evaluate("""() => [document.querySelector('.transcript').dataset.sessionKey,
                __mic === __deckMic, __mic.stream.getTracks().map((t) => t.readyState)]"""),
            await page.locator(".deck-voice-frame-who").text_content(),
        ]
        still_listening = await page.evaluate(_LISTENING)
        # 🎤 switched off (🎧 still reads replies): the head no longer says it listens. The
        # frame covers 🎤, so it steps aside while the test taps it.
        aside = "(d) => { document.querySelector('[data-deck-voice-frame]').style.display = d; }"
        await page.evaluate(aside, "none")
        await mic.click()
        await page.evaluate(aside, "")
        await wait_until(page, "the head says 🎤 is off", """() => document.querySelector(
            '.deck-voice-frame-who').textContent.includes('🎤 off')""")
        reading_only = await page.locator(".deck-voice-frame-who").text_content()
        # Its longest wording still leaves ← "Talk here" and × whole on a 360px phone (#5008).
        head_fits = await page.evaluate("""() => [...document.querySelectorAll(
            '.deck-voice-frame-head button')].map((b) => b.getBoundingClientRect())
            .every((r) => r.width > 0 && r.left >= 0 && r.right <= innerWidth)""")
        await page.evaluate(aside, "none")
        await mic.click()
        await page.evaluate(aside, "")
        await wait_until(page, "the head says it listens", """() => document.querySelector(
            '.deck-voice-frame-who').textContent === '🎧 Deck chat listens'""")
        listening_again = await page.locator(".deck-voice-frame-who").text_content()
        heard = line.sounds
        await _until(page, "the sound goes to the deck chat", lambda: line.sounds > heard + 5)

        # Back closes the frame alone: the deck chat stays, listening as it was, never
        # opened again in place.
        await page.evaluate("""() => { window.__deckMic = window.__mic;
            document.querySelector('.session-detail').__kept = true; }""")
        await page.go_back()
        await wait_until(page, "the frame closed",
                         "() => !document.querySelector('[data-deck-voice-frame]')")
        await page.wait_for_timeout(300)
        after_back = [page.url.endswith("/sessions/codex:test:sid"),
                      await page.evaluate("""() => [__mic === __deckMic,
                          !!document.querySelector('.session-detail').__kept]"""),
                      await page.evaluate(_LISTENING)]
        # Forward onto the frame's entry leaves the deck chat as it is too.
        await page.go_forward()
        await page.wait_for_timeout(300)
        after_forward = await page.evaluate("""() => [__mic === __deckMic,
            !!document.querySelector('.session-detail').__kept,
            !!document.querySelector('[data-deck-voice-frame]')]""")
        # Back off that now-empty entry again: still the same deck chat and microphone.
        await page.go_back()
        await page.wait_for_timeout(300)
        after_back_again = [page.url.endswith("/sessions/codex:test:sid"),
                            await page.evaluate("""() => [__mic === __deckMic,
                                !!document.querySelector('.session-detail').__kept]"""),
                            await page.evaluate(_LISTENING)]

        # A link tapped on the deck chat opens over it too; × closes it.
        await page.locator("a.back").click()
        await page.locator("[data-deck-voice-frame]").wait_for()
        tapped = await frame_el.get_attribute("src")
        # The new-chat form's plain Dictate 🎤 is hidden in the frame too: one microphone.
        front = await (await frame_el.element_handle()).content_frame()
        await wait_until(front, "the front page knows it too",
                         "() => document.documentElement.classList.contains('voice-held-above')")
        dictate = await front.evaluate("""() => [...document.querySelectorAll(
            '[data-speech-button]')].filter((b) => b.offsetParent !== null).length""")
        # Back closes the front page shown there: it holds Back only as a page of its own (#6040).
        await page.go_back()
        await wait_until(page, "Back closed the front page over the deck chat",
                         "() => !document.querySelector('[data-deck-voice-frame]')")
        await page.locator("a.back").click()
        await frame_el.wait_for()
        await page.locator("[data-deck-voice-close]").click()
        await page.wait_for_timeout(300)
        after_close = [await page.locator("[data-deck-voice-frame]").count(),
                       page.url.endswith("/sessions/codex:test:sid"),
                       await page.evaluate("__mic === __deckMic"),
                       await page.evaluate(_LISTENING)]

        # ...and with it on, after the frame came and went: the pane's own Back steps stay
        # its own. (Back off the pane reloads the chat in place, as on master; voice mode
        # carries on into it.)
        diff_on = await _diff_back_and_close(page)
        await wait_until(page, "voice mode listens again", _LISTENING)

        # A chat in the frame is a bare pane with no top bar: the head's ← opens the front
        # page in its place there (#5008), the deck chat listening on; × still closes it.
        await page.evaluate("window.__deckMic = window.__mic")
        await page.evaluate(jump, 3)
        await frame_el.wait_for()
        await page.locator("[data-deck-voice-front]").click()
        await wait_until(page, "the front page opened in the frame", """() => document
            .querySelector('[data-deck-voice-frame] iframe').contentWindow.location.pathname
            === '/'""")
        front_page = await (await frame_el.element_handle()).content_frame()
        await front_page.wait_for_load_state()
        # The front page whole, with its own top bar and links on.
        on_front = [
            await front_page.evaluate("""() => [
                document.body.classList.contains('front-page'),
                document.querySelector('.topbar').offsetParent !== null]"""),
            await page.evaluate("__mic === __deckMic"),
            await page.evaluate(_LISTENING),
            # No chat to talk in on the front page: "Talk here" goes until one opens.
            await page.locator("[data-deck-voice-here]").is_visible(),
        ]
        # A chat the front page opens in place there brings it back, with no page load;
        # Back inside the frame to the front page hides it again.
        here_shown = "() => !document.querySelector('[data-deck-voice-here]').hidden"
        await front_page.evaluate("AgentDeckSessionNavigation.open('/sessions/codex:test:other')")
        await wait_until(page, "Talk here came back over the chat", here_shown)
        await front_page.evaluate("history.back()")
        await wait_until(page, "Talk here went on the front page",
                         "() => document.querySelector('[data-deck-voice-here]').hidden")
        await page.locator("[data-deck-voice-close]").click()
        await wait_until(page, "the frame closed",
                         "() => !document.querySelector('[data-deck-voice-frame]')")

        # "Talk here": the chat in the frame takes the deck chat's place, with voice mode.
        await page.evaluate(jump, 2)
        await frame_el.wait_for()
        await page.locator("[data-deck-voice-here]").click()
        await wait_until(page, "the other chat opened in place",
                         "() => document.querySelector('.transcript').dataset.sessionKey"
                         " === 'codex:test:other'")
        await wait_until(page, "voice mode runs in the chat opened", """() =>
            document.documentElement.classList.contains('voice-on') && !AgentDeckVoiceTalk.on()""")
        talked_here = [page.url.endswith("/sessions/codex:test:other"),
                       await page.locator("[data-deck-voice-frame]").count(),
                       await page.locator("[data-deck-voice-hold]").count()]
        await browser.close()

    assert unticked == "false"
    assert ticked == ["true", False, "1"]
    assert on_front == [[True, True], True, True, False]
    assert framed == [
        "/sessions/codex:test:other?pane=extra",
        [True, False, "none"],
        ["codex:test:sid", True, ["live"]],
        "🎧 Deck chat listens",
    ]
    assert still_listening
    assert reading_only == "🎧 Deck chat reads replies, 🎤 off"
    assert head_fits
    assert listening_again == "🎧 Deck chat listens"
    assert len(line.lines) == 1  # one conversation all along
    assert after_back == [True, [True, True], True]
    assert after_forward == [True, True, False]
    assert after_back_again == [True, [True, True], True]
    assert diff_off == [False, False, [False, False]]
    assert diff_on == [False, False, [False, False]]
    assert dictate == 0
    assert tapped == "/"
    assert after_close == [0, True, True, True]
    assert talked_here == [True, 0, 0]


# The frequency of every tone the page starts, the fake microphone's own included.
_TONES = """
(() => {
  window.__tones = [];
  const start = OscillatorNode.prototype.start;
  OscillatorNode.prototype.start = function (...args) {
    window.__tones.push(this.frequency.value);
    return start.apply(this, args);
  };
})();
"""

# A microphone for host listening: a tone the test turns up ("speech") and down.
# `__asked` keeps the audio settings of each open, `__liveAtOpen` how many streams
# it gave were still open then, and `__devices` is what the page sees connected
# (#3842).
# Sound arriving between two listeners (#5161 review): once a listener ends with held
# audio left over and no next one has started, a chunk of silence is handed to the
# capture as the microphone would, and counted as kept or lost.
_HANDOFF_PROBE = """
(() => {
  let shared;
  Object.defineProperty(window, 'AgentDeckDictation', {
    configurable: true,
    get() { return shared; },
    set(value) {
      const Capture = value.Capture;
      value.Capture = function (ctx, opened) {
        const cap = new Capture(ctx, opened);
        let sink = cap.sink;
        Object.defineProperty(cap, 'sink', {
          get() { return sink; },
          set(next) {
            sink = next;
            if (next || !window.__handoff) return;
            queueMicrotask(() => {
              if (cap.sink || !cap.carry.length) return;
              const chunk = new Float32Array(4096);
              chunk.level = 0;
              chunk.mic = cap.micName;
              if (cap.keep) { cap.carry.push(chunk); window.__handoff.kept += 1; }
              else window.__handoff.lost += 1;
            });
          },
        });
        return cap;
      };
      value.Capture.prototype = Capture.prototype;
      shared = value;
    },
  });
})();
"""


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


def _peak(samples: bytes) -> int:
    import array

    return max(map(abs, array.array("h", samples)), default=0)


def _said_levels(samples: bytes) -> str:
    """The names of the levels said in 16-bit audio, in order: "alpha" at 0.5, "bravo" at
    0.3, "charlie" at 0.15. Quieter sound has no name."""
    import array
    from itertools import groupby

    levels = array.array("h", samples)
    peaks = [max(map(abs, levels[at:at + 320])) for at in range(0, len(levels), 320)]
    named = ["alpha" if peak > 13000 else "bravo" if peak > 7000
             else "charlie" if peak > 1500 else "" for peak in peaks]
    # A name of under 60 ms is the edge of a louder one, and a gap of under 500 ms is no
    # pause: sound a busy computer lost inside a word, or the silent chunks of 85 ms
    # `_HANDOFF_PROBE` adds, up to five, while one is said.
    runs = [(name, len(list(run))) for name, run in groupby(named)]
    lasting = [name for name, length in runs if length >= (3 if name else 25)]
    return " ".join(name for name, _run in groupby(lasting) if name)


@pytest.mark.browser
async def test_voice_mode_keeps_every_phrase_said_while_a_slow_host_hears_one(tmp_path):
    """Words said while a slow host hears a phrase reach the next listener all at
    once. A phrase ending inside them leaves the rest for the one after it, so a
    clause in the middle of a message is not dropped (#5161: three phrases said while
    the speech service loaded after a restart; the middle one never arrived). Each
    phrase is said at its own level, and the host names it by that level. Four 8 s
    quiet stretches inside the held audio are no broken microphone, sound that comes
    between two listeners then joins the rest (#5161 review). A question box asked during that wait
    sends nothing said to it as a message, and is listened to once the wait is over
    (#5161 review 3).

    The host names every level in a clip, in order, as a real one hears every word: a busy
    page can lose the audio of a pause, and two phrases then come as one clip (#6360).
    What is said during a wait is said once that wait has begun."""
    import asyncio
    import json
    import re

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["speech_language"] = "auto"
    # A minute of held quiet must not hand listening to "Hey Jarvis" first.
    app.state.templates.env.globals["voice_idle_seconds"] = 300
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(_TONES)
        await context.add_init_script(_HANDOFF_PROBE)
        page = await context.new_page()
        sent, heard = [], []
        host = {"slow": 0.0}
        # The fast agent: how often it was asked, and whether it may answer yet.
        agent = {"asked": 0, "answers": asyncio.Event()}
        agent["answers"].set()

        async def inject(route):
            sent.append(unquote_plus(route.request.post_data or ""))
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def transcribe(route):
            body = route.request.post_data_buffer[44:]
            words = _said_levels(body)
            if words:
                heard.append(words)
            if words.startswith("alpha") and host.get("name"):
                words = f"Hey Jarvis, {words}"
            wait = host["slow"]
            if isinstance(wait, list):
                wait = wait.pop(0) if wait else 0.0
            else:
                host["slow"] = 0.0
            if wait:
                await asyncio.sleep(wait)
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"text": words, "language": "en"}))

        async def fast_agent(route):
            agent["asked"] += 1
            await agent["answers"].wait()
            await route.fulfill(status=503)

        async def say_and_wait_for_the_agent():
            """Say "alpha" and return once the fast agent, which holds its answer, is asked."""
            sent.clear()
            heard.clear()
            agent["answers"].clear()
            asked = agent["asked"]
            await page.evaluate("__mic.steps([[0.5, 500]])")
            await _until(page, "the fast agent is asked", lambda: agent["asked"] > asked)
            assert "alpha" in heard and "bravo" not in " ".join(heard), heard

        async def say_bravo():
            await page.evaluate("__mic.steps([[0.3, 500]])")
            await page.wait_for_timeout(1500)

        def said():
            return re.findall(r"alpha|bravo|charlie", " ".join(sent))

        async def sent_once(last, seconds):
            for _ in range(seconds * 10):
                if last in said():
                    break
                await page.wait_for_timeout(100)
            # Nothing more comes after it.
            await page.wait_for_timeout(2500)
            return said()

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.route("**/api/speech/say", lambda route: route.fulfill(
            status=200, body=_silent_wav(), content_type="audio/wav"))
        await page.route("**/api/voice/narrate", lambda route: route.fulfill(status=204))
        await page.route("**/api/voice/heard", fast_agent)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await _voice_on(page)
        listening = """() => document.querySelector('[data-voice-button]')
            .getAttribute('data-voice-state') === 'listening'"""
        await wait_until(page, "it listens after saying it is on", listening)
        await page.wait_for_timeout(1500)

        # The first phrase waits 4 s on the host; the next two, with a pause between
        # them, are said meanwhile: one message, each phrase once, in order.
        host["slow"] = 4.0
        await page.evaluate("__mic.steps([[0.5, 500], [0, 1200], [0.3, 500], [0, 1200],"
                            " [0.15, 500]])")
        assert await sent_once("charlie", 15) == ["alpha", "bravo", "charlie"], (sent, heard)
        assert len(sent) == 1, sent

        # Two coughs the slow host finds no words in, the second said while the first
        # is heard, then five stretches of the 8 s with no speech that end a listener,
        # all in held audio: they end in a moment, yet listening goes on, and the
        # phrase after them is sent (#5161 helper checks and review). One slow phrase
        # alone holds under 30 s, its answer's limit: under the four quick ends allowed.
        await wait_until(page, "it listens again", listening, timeout=15000)
        await page.wait_for_timeout(1500)
        sent.clear()
        heard.clear()
        await page.evaluate("window.__handoff = {kept: 0, lost: 0}")
        host["slow"] = [25.0, 29.0]
        await page.evaluate("__mic.steps([[0.04, 500], [0, 20000], [0.04, 500], [0, 33500],"
                            " [0.15, 500]])")
        got = await sent_once("charlie", 75)
        assert got == ["charlie"], (sent, heard)
        # Sound that came between two of those listeners joined the held rest.
        handoff = await page.evaluate("window.__handoff")
        assert handoff["kept"] >= 1 and handoff["lost"] == 0, handoff

        # "Hey Jarvis, <message>" while it waits for the name stops listening until the
        # fast agent answers: it is sent once, and words said meanwhile with no name go
        # nowhere, as any in Jarvis.
        async def fresh_page():
            fresh = await context.new_page()
            await fresh.route("**/sessions/codex:test:sid/inject", inject)
            await fresh.route("**/api/speech/transcribe*", transcribe)
            await fresh.route("**/api/speech/say", lambda route: route.fulfill(
                status=200, body=_silent_wav(), content_type="audio/wav"))
            await fresh.route("**/api/voice/narrate", lambda route: route.fulfill(status=204))
            await fresh.route("**/api/voice/heard", fast_agent)
            await fresh.goto(f"{base_url}/sessions/codex:test:sid")
            await fresh.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
            return fresh

        app.state.templates.env.globals["voice_idle_seconds"] = 2
        page = await fresh_page()
        await page.locator("form.inject-form [data-voice-button]").click()
        await _pick(page, "jarvis")
        await wait_until(page, "it waits for the name", """() => document.querySelector(
            '[data-voice-button]').getAttribute('data-voice-state') === 'waiting'""",
                         timeout=15000)
        await page.wait_for_timeout(1000)
        host["name"] = True
        await say_and_wait_for_the_agent()
        await say_bravo()
        agent["answers"].set()
        assert await sent_once("alpha", 20) == ["alpha"], (sent, heard)
        await wait_until(page, "it waits for the name after the send", """() =>
            document.querySelector('[data-voice-button]').getAttribute('data-voice-state')
            === 'waiting'""", timeout=20000)
        await page.wait_for_timeout(1500)
        assert said() == ["alpha"], (sent, heard)

        # The same wait, left for the side chat, or met by a question box: the words
        # held during it were for the chat it was in, so they are never heard, nor sent
        # to the side chat or as the box's answer (#5161 review).
        waiting = """() => document.querySelector('[data-voice-button]')
            .getAttribute('data-voice-state') === 'waiting'"""
        def ask(key, option):
            return ("""() => { const slot = document.getElementById('pending-interaction-slot');
            slot.innerHTML = '<div id="pending-interaction"><h2>Pick</h2>'
              + '<form data-interaction-kind="question">'
              + '<input type="hidden" name="interaction_id" value="KEY">'
              + '<fieldset><p class="interaction-prompt">Which one?</p>'
              + '<label><input type="radio" name="a" value="OPTION"><strong>OPTION</strong>'
              + '</label></fieldset></form></div>';
            slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true })); }"""
                    .replace("KEY", key).replace("OPTION", option))

        box = ask("q-5161", "X")
        gone = """() => { const slot = document.getElementById('pending-interaction-slot');
            slot.innerHTML = '';
            slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true })); }"""
        side = """() => document.dispatchEvent(new CustomEvent('agentdeck:side-mode',
            { detail: { mode: 'side' } }))"""
        for leave in (side, box):
            await wait_until(page, "it waits for the name again", waiting, timeout=20000)
            await page.wait_for_timeout(1000)
            await say_and_wait_for_the_agent()
            await say_bravo()
            await page.evaluate(leave)
            agent["answers"].set()
            await page.wait_for_timeout(5000)
            assert "bravo" not in " ".join(heard + sent), (heard, sent)
            await page.evaluate("""() => document.dispatchEvent(new CustomEvent(
                'agentdeck:side-mode', { detail: { mode: 'main' } }))""")
            # Words not sent stay in the box as a draft, which the next ones would join.
            await page.locator("form.inject-form textarea").fill("")

        # A box that opens and closes during that wait: what was said to it is not
        # held for the chat, so it is not sent once the fast agent answers, and
        # listening goes on (#5161 review 3).
        await page.evaluate(gone)
        await wait_until(page, "it waits for the name once more", waiting, timeout=20000)
        await page.wait_for_timeout(1000)
        await say_and_wait_for_the_agent()
        await page.evaluate(ask("q-5161-b", "X"))
        await say_bravo()
        await page.evaluate(gone)
        agent["answers"].set()
        assert await sent_once("alpha", 15) == ["alpha"], (sent, heard)
        assert "bravo" not in " ".join(heard), heard
        await wait_until(page, "it waits for the name after the box", waiting, timeout=20000)

        # In After replies, a box asked while the fast agent answers is listened to once
        # that wait is over, rather than left with nothing listening (#5161 review 3).
        app.state.templates.env.globals["voice_idle_seconds"] = 300
        page = await fresh_page()
        await _pick(page, "after")
        await page.locator("form.inject-form [data-voice-mic]").click()
        await wait_until(page, "a tap listens", listening)
        await page.wait_for_timeout(1000)
        host["name"] = False
        await say_and_wait_for_the_agent()
        await page.evaluate(ask("q-5161-c", "Bravo"))
        await page.wait_for_timeout(1000)
        agent["answers"].set()
        assert await sent_once("alpha", 5) == ["alpha"], (sent, heard)
        await wait_until(page, "it listens to the box", listening, timeout=10000)
        await page.evaluate("__mic.steps([[0.3, 500]])")
        await wait_until(page, "the box's answer is picked", """() => !!document.querySelector(
            '#pending-interaction input[value="Bravo"]:checked')""", timeout=10000)
        assert "bravo" not in " ".join(sent), sent
        await browser.close()


@pytest.mark.browser
async def test_voice_mode_listens_and_speaks_through_the_host(tmp_path):
    """With a speech service, in a browser with no speech of its own (Firefox), a phrase
    is cut at its pause, posted to the host and sent; Finnish heard asks for a Finnish
    answer, read with the Finnish voice; a dead service turns voice mode off (#3409).
    English words the host took for Finnish ask for no Finnish, and a reply is read in
    the language it is written in (#3417). Once no words come it waits for "Hey
    Jarvis": other words are let go of, "Hey Jarvis" alone listens saying nothing, and the
    words after it are sent (#3425, #3476). Noise that stays up after speech still
    ends the phrase, the wait for "Hey Jarvis" starts after the page's idle seconds, and a
    service that crashed and restarts is waited for (#3424). A cough or a fan after
    the words does not hold the send back for good, even with a slow host (#3449)."""
    import asyncio
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    from agentdeck.voice_mode import VOICE_LINE_FI

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["speech_language"] = "auto"
    app.state.templates.env.globals["voice_idle_seconds"] = 5
    wav = _silent_wav()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(_TONES)
        page = await context.new_page()
        await page.clock.install()
        sent, said, phrases, seconds = [], [], [], []
        host = {"up": True, "fail": 0}
        heard = [{"text": "lisää testi", "language": "fi"}]

        async def inject(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def say(route):
            said.append(json.loads(route.request.post_data))
            await route.fulfill(status=200, body=wav, content_type="audio/wav")

        async def transcribe(route):
            query = route.request.url.partition("?")[2]
            phrases.append((query, route.request.post_data_buffer[:4]))
            # Each phrase's length of audio, at the WAV's 16-bit mono byte rate.
            body = route.request.post_data_buffer
            seconds.append((len(body) - 44) / int.from_bytes(body[28:32], "little"))
            if not host["up"] or host["fail"]:
                host["fail"] = max(0, host["fail"] - 1)
                await route.fulfill(status=503, body="{}", content_type="application/json")
                return
            if host.get("slow"):
                await asyncio.sleep(host["slow"])
            if host.get("hang"):
                hang = host.pop("hang")
                await hang.wait()
                with contextlib.suppress(Exception):  # the page gave up on it
                    await route.fulfill(status=200, content_type="application/json", body="{}")
                return
            body = json.dumps(heard[-1])
            await route.fulfill(status=200, content_type="application/json", body=body)

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/say", say)
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.route("**/api/voice/narrate", lambda route: route.fulfill(status=204))
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        await button.wait_for(state="visible")
        # A send mid-turn is acknowledged once the chat stays quiet for 0.3 s (#3799).
        await page.evaluate(_QUIET + "('0.3 600')")
        await _voice_on(page)
        listening = """() => document.querySelector('[data-voice-button]')
            .getAttribute('data-voice-state') === 'listening'"""
        await wait_until(page, "it listens after saying it is on", listening)

        # Half a second of quiet speech, then quiet: one phrase goes to the host, and
        # its words are sent a second later with the Finnish line. Its level, 0.011,
        # is a quiet speaker on a phone's plain microphone, once under the line (#4020).
        await page.evaluate(_TURN + "(['thinking', null])")
        await wait_until(page, "it listens while the agent works", listening)
        # Said in the very first chunk, before any room was heard, it starts one too.
        first = await page.evaluate("new AgentDeckDictation.Gate(85).loud(0.0106, false)")
        assert first is True
        # Road rumble under 150 Hz barely counts toward how loud a chunk is; a voice's
        # pitch above it does (#4249). The filter's memory carries across chunks.
        rumble = await page.evaluate("""() => [60, 1000].map((hz) => {
            const filter = new AgentDeckDictation.Rumble(48000);
            const chunk = () => Float32Array.from({ length: 4096 }, (_, i) =>
                0.3 * Math.sin(2 * Math.PI * hz * i / 48000));
            filter.level(chunk());
            return Math.round(filter.level(chunk()) * 1000) / 1000;
        })""")
        assert rumble[0] < 0.04 and rumble[1] > 0.19
        await page.evaluate("__mic.level(0.015)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        for _ in range(40):
            if len(said) > 1:
                break
            await page.wait_for_timeout(100)

        # English words Whisper called Finnish (#3417), said while the agent works:
        # sent with the plain line.
        await wait_until(page, "it listens while the agent works", listening)
        # The room stays a little loud after the words (#3424): learned while it
        # lasts, that noise counts as quiet, and the phrase still ends.
        heard.append({"text": "What has happened in the last hour?", "language": "fi"})
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0.05)")
        for _ in range(80):
            if len(sent) > 1:
                break
            await page.wait_for_timeout(100)
        await page.evaluate("__mic.level(0)")
        for _ in range(40):
            if len(said) > 2:
                break
            await page.wait_for_timeout(100)

        # The reply's 🔊 paragraph is read with the Finnish voice.
        await wait_until(page, "it listens after the acknowledgements", listening)
        await page.evaluate(
            _TURN + "(['idle', '🔊 Valmis, testi lisätty.<br><br>Lisää ruudulla.'])"
        )
        for _ in range(60):
            if len(said) > 3:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it listens again", listening)

        # A reply in Finnish to the plain line is still read with the Finnish voice.
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 Virhe korjattu.'])")
        for _ in range(60):
            if len(said) > 4:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it listens again", listening)

        # Nothing said for the idle seconds: it waits for "Hey Jarvis" (#3425).
        state = ("() => document.querySelector('[data-voice-button]')"
                 ".getAttribute('data-voice-state')")
        draft = "() => document.querySelector('form.inject-form textarea').value"

        async def say_phrase(text):
            heard.append({"text": text, "language": "en"})
            asked = len(phrases)
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(500)
            await page.evaluate("__mic.level(0)")
            for _ in range(40):
                if len(phrases) > asked:
                    break
                await page.wait_for_timeout(100)
            await page.wait_for_timeout(1500)

        await _pick(page, "jarvis")
        await wait_until(page, "it waits for the wake word",
                         f"() => ({state})() === 'waiting'")
        await say_phrase("What time is it?")
        chatter = [len(sent), await page.evaluate(f"({state})()"), await page.evaluate(draft)]
        quiet = len(said)
        await say_phrase("Hey Jarvis.")
        await wait_until(page, "it listens after the wake word", listening, timeout=5000)
        yes = said[quiet:]
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits again", f"() => ({state})() === 'waiting'")
        # Waiting in Jarvis, neither a turn's 🔊 note nor its end listens without the name.
        await page.evaluate(_TURN + "(['thinking', null])")
        noting = len(said)
        await page.evaluate(_TURN + "(['thinking', '🔊 Checking the logs.'])")
        for _ in range(60):
            if len(said) > noting:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "the note leaves it waiting",
                         f"() => ({state})() === 'waiting'", timeout=5000)
        mid_turn = [said[noting:], await page.evaluate(f"({state})()")]
        await page.evaluate(_TURN + "(['idle', '🔊 Logs are clean.'])")
        for _ in range(60):
            if "Logs are clean." in [line["text"] for line in said[noting:]]:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it waits after the turn", f"() => ({state})() === 'waiting'",
                         timeout=8000)
        # Nothing is said at a send with no turn (#3799); it listens again after it.
        async def after_ack(count):
            await wait_until(page, "it listens after the send", listening)

        acked = len(said)
        await say_phrase("Hey, Jarvis. Run the tests.")
        await wait_until(page, "it waits after the words were sent",
                         f"() => ({state})() === 'waiting'", timeout=5000)
        await _listen_on(page)
        await after_ack(acked)

        # 🎤 tapped off lets go of the recording; on again, it opens a new one (#3540).
        await page.evaluate("window.__first = __mic.stream")
        mic_stopped = await page.evaluate(
            "() => __first.getTracks().map((t) => t.readyState)")
        await _pick(page, "off")
        mic_muted = await page.evaluate(
            "() => __first.getTracks().map((t) => t.readyState)")
        await _listen_on(page)
        await wait_until(page, "on again, it listens on a new recording", """() =>
            __mic.stream !== __first && document.querySelector('[data-voice-button]')
            .getAttribute('data-voice-state') === 'listening'""")

        # In Jarvis, no words for the page's 5 s (#3424): it waits for "Hey Jarvis".
        await _pick(page, "jarvis")
        await page.locator("form.inject-form [data-voice-mic]").click()
        await wait_until(page, "a tap listens in Jarvis", listening)
        await wait_until(page, "it waits after the idle seconds",
                         f"() => ({state})() === 'waiting'", timeout=8000)
        idled = await page.evaluate(_BUBBLE)
        await _listen_on(page)
        await wait_until(page, "it listens again after the wait", listening)

        # The service crashes once: the phrase is sent again once it is back.
        host["fail"] = 1
        acked = len(said)
        before_crash = len(phrases)
        heard.append({"text": "still there", "language": "en"})
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(300)
        await page.evaluate("__mic.level(0)")
        await wait_until(page, "it says the service is restarting", """() =>
            document.querySelector('.voice-control .speech-status').textContent
            === 'Speech service restarting · trying again…'""")
        for _ in range(60):
            if len(sent) > 3:
                break
            await page.wait_for_timeout(100)

        # One long steady sentence is one phrase: the room is not learned inside it,
        # so it is not cut once its own level would have become the room. Steady
        # noise at 60 % of it after the words is still a pause (#3424).
        await after_ack(acked)
        acked = len(said)
        long_asked = len(phrases)
        heard.append({"text": "a long sentence", "language": "en"})
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(6000)
        await page.evaluate("__mic.level(0.3)")
        for _ in range(50):
            if len(sent) > 4:
                break
            await page.wait_for_timeout(100)
        long_posts = len(phrases) - long_asked
        # Sound back inside a pause drops the pass asked early in it (#3765): a dip
        # in the fake microphone's audio on a loaded host can post one of those
        # before the last, which still holds the whole sentence (#4448).
        long_seconds = seconds[long_asked:]
        await after_ack(acked)
        acked = len(said)
        # Louder noise after a short phrase (0.5 then 0.2) ends it too; the noise
        # that ended it starts no phrase of its own.
        heard.append({"text": "over the noise", "language": "en"})
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0.2)")
        for _ in range(50):
            if len(sent) > 5:
                break
            await page.wait_for_timeout(100)
        noisy_posts = len(phrases) - long_asked - long_posts
        await page.evaluate("__mic.level(0)")
        await after_ack(acked)

        # Sound starting while words wait to be sent holds them back, but coughs the
        # host hears no words in let them go, however many follow each other inside
        # the second, and so does noise that goes on: it is checked for words after
        # 2 s (#3449).
        async def words_then_noise(text, coughs, slow=0):
            heard.append({"text": text, "language": "en"})
            asked, count = len(phrases), len(sent)
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(500)
            await page.evaluate("__mic.level(0)")
            for _ in range(40):
                if len(phrases) > asked:
                    break
                await page.wait_for_timeout(50)
            # Posted early in its pause (#3765): a cough before the pause ends would
            # still join the phrase.
            await page.wait_for_timeout(600)
            heard.append({"text": "", "language": "en"})
            host["slow"] = slow
            # A cough every 1.2 s: each phrase ends, and the next starts within the
            # second that used to start the wait again.
            for _ in range(coughs):
                await page.evaluate("__mic.level(0.4)")
                await page.wait_for_timeout(300)
                await page.evaluate("__mic.level(0)")
                await page.wait_for_timeout(900)
                if len(sent) > count:
                    break
            # Coughs: sent while they still go on, not only once they stop.
            if coughs:
                during = len(sent) > count
                await page.wait_for_timeout(1500 + slow * 2000)
                host["slow"] = 0
                return during
            await page.evaluate("__mic.level(0.4)")
            for _ in range(50):
                if len(sent) > count:
                    break
                await page.wait_for_timeout(100)
            await page.evaluate("__mic.level(0)")
            await page.wait_for_timeout(1500)
            return len(sent) > count

        # A slow host: the next cough is kept while the last is transcribed, and
        # replayed into the next phrase, which must not cancel a send already due.
        # Last, as the wait for its slow answers outlasts the idle seconds.
        noise_sends = [await words_then_noise("after a cough", 8),
                       await words_then_noise("over a fan", 0)]

        # Sent at once as that cough ends, the phrase waits on the fast agent: a
        # cough then heard as words is not written into the draft it is sent from,
        # in its place (#3514).
        async def fast_slowly(route):
            heard.append({"text": "spoken over it", "language": "en"})
            await asyncio.sleep(4)
            heard.append({"text": "", "language": "en"})
            await route.fulfill(status=503, body="{}", content_type="application/json")

        await page.route("**/api/voice/heard", fast_slowly)
        noise_sends.append(await words_then_noise("after slow coughs", 8, slow=1.5))
        await page.unroute("**/api/voice/heard")

        # The deck stalls on a phrase (#3969): the bubble stops saying "Listening…",
        # and the request unanswered for 30 s is sent again, which gets through and
        # sends the words once.
        await _listen_on(page)
        await wait_until(page, "it listens before the stall", listening)
        stalled = asyncio.Event()
        host["hang"] = stalled
        before_stall = len(sent)
        tones_stall = await page.evaluate("__tones.length")
        heard.append({"text": "after the stall", "language": "en"})
        bubble = _BUBBLE
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(300)
        await page.evaluate("__mic.level(0)")
        await wait_until(page, "it says it waits for the deck",
                         f"() => {bubble} === 'Still making out your words…'", timeout=10000)
        # The wait is heard too (#4981): one low beep for all the requests waiting
        # (the early pass and the whole phrase), and one more each 15 s it lasts.
        low_beeps = f"__tones.slice({tones_stall}).filter(f => f === 220).length"
        beeps = [await page.evaluate(low_beeps)]
        for step in (8000, 9000, 13000):
            await page.clock.fast_forward(step)
            beeps.append(await page.evaluate(low_beeps))
        await wait_until(page, "it says the deck did not answer",
                         f"() => {bubble} === 'No answer from the deck · trying again…'")
        # Under 15 s after the first, none; past it, one, and none more before the
        # retry at 30 s.
        assert beeps == [1, 1, 2, 2], beeps
        stalled.set()
        for _ in range(60):
            if len(sent) > before_stall:
                break
            await page.wait_for_timeout(100)
        await page.wait_for_timeout(2000)
        # The 30 s jump outlasts the idle seconds, so it may wait for the wake word.
        await wait_until(page, "the retry gets through and it listens again",
                         f"() => ['Listening…', null]"
                         f".includes({bubble})", timeout=10000)

        # The Send button is off when a phrase ends (#4825): nothing is sent, and it
        # says so aloud for someone away from the screen, then listens again.
        await _listen_on(page)
        await wait_until(page, "it listens before Send goes off", listening)
        send_off = """() => document.querySelector(
            '#composer-controls button[type="submit"]:not(.stop-button)').disabled = true"""
        await page.evaluate(send_off)
        before_off, said_off = len(sent), len(said)
        tones_off = await page.evaluate("__tones.length")
        heard.append({"text": "while send is off", "language": "en"})
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(300)
        await page.evaluate("__mic.level(0)")
        for _ in range(60):
            if len(said) > said_off:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it listens after saying it was not sent", listening)
        not_sent = [len(sent) - before_off, [line["text"] for line in said[said_off:]]]
        # No "heard" beep with Send off: it says "not sent" instead (#4901).
        beeped_off = await page.evaluate(f"__tones.slice({tones_off})")
        await page.evaluate(send_off.replace("= true", "= false"))
        # Send goes off while the fast agent answers (#4825 review): it is said too.
        async def send_goes_off(route):
            await page.evaluate(send_off)
            await route.fulfill(status=503, body="{}", content_type="application/json")

        # "Hey Jarvis" and the words in one breath send at once, so Send is read
        # again once the fast agent answers.
        await page.route("**/api/voice/heard", send_goes_off)
        await _pick(page, "jarvis")
        await wait_until(page, "it waits before Send goes off later",
                         f"() => ({state})() === 'waiting'", timeout=8000)
        before_off, said_off = len(sent), len(said)
        heard.append({"text": "Hey Jarvis, while send goes off.", "language": "en"})
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(300)
        await page.evaluate("__mic.level(0)")
        for _ in range(60):
            if len(said) > said_off:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it waits after saying it went unsent",
                         f"() => ({state})() === 'waiting'", timeout=8000)
        not_sent.append([len(sent) - before_off, [line["text"] for line in said[said_off:]]])
        await page.unroute("**/api/voice/heard")
        await page.evaluate(send_off.replace("= true", "= false"))

        # The service goes away: it turns off once the retries run out.
        # A sound as short as a clipped "ei" (120 ms) is enough to reach the host.
        await page.locator("form.inject-form [data-voice-mic]").click()
        await wait_until(page, "a tap listens", listening)
        before_down = len(phrases)
        host["up"] = False
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(120)
        await page.evaluate("__mic.level(0)")
        await wait_until(page, "voice mode turned off", """() => document.querySelector(
            '[data-voice-button]').getAttribute('aria-pressed') === 'false'""", timeout=15000)
        status = await page.locator(".voice-control .speech-status").text_content()
        await browser.close()

    assert said[0] == {"text": "Voice mode on.", "language": "en"}
    # Each send mid-turn is acknowledged once the chat stays quiet, in the language it
    # asked for (#3444, #3799).
    assert said[1:3] == [{"text": "Selvä, työn alla.", "language": "fi"},
                         {"text": "Got it, working on it.", "language": "en"}]
    assert said[3] == {"text": "Valmis, testi lisätty.", "language": "fi"}
    assert said[4] == {"text": "Virhe korjattu.", "language": "fi"}
    # The first phrase is the host's own call; later ones carry what it heard, by
    # the words. Each is marked voice mode's, so the speech bench can tell (#3934),
    # and names the microphone that heard it, the fake one here (#4249).
    # An early pass also names its own id, for its bench line (#4540).
    mic = "MediaStreamAudioDestinationNode"
    assert re.search(r"&id=[0-9a-z]+&", phrases[0][0]), phrases[0]
    # Each names when the page made it, so the deck logs one long on its way (#4981).
    assert all(re.search(r"&made=[0-9a-z]{8}&", query) for query, _ in phrases[:3]), phrases
    assert [(re.sub(r"&(id|made)=[0-9a-z]+", "", query), head)
            for query, head in phrases[:3]] == [
        ("source=voice&mic=" + mic, b"RIFF"),
        ("source=voice&language=fi&mic=" + mic, b"RIFF"),
        ("source=voice&language=en&mic=" + mic, b"RIFF"),
    ]
    # The crashed phrase is sent twice; the long one is not cut: the phrase that ends
    # it holds all its 6 s, and any early pass before it is only a start of it, never
    # the sentence again; the last one once and three retries, after its early pass,
    # which is asked once (#4540).
    assert long_asked - before_crash == 2
    assert long_posts >= 1 and long_seconds[-1] >= 6, long_seconds
    assert all(early < long_seconds[-1] - 1 for early in long_seconds[:-1]), long_seconds
    assert noisy_posts == 1
    assert len(phrases) - before_down == 5
    assert noise_sends == [True, True, True]
    assert len(sent) == 10
    assert "after+the+stall" in sent[9] or "after the stall" in sent[9]
    assert "after+a+cough" in sent[6] or "after a cough" in sent[6]
    assert "over+a+fan" in sent[7] or "over a fan" in sent[7]
    assert "after+slow+coughs" in sent[8] or "after slow coughs" in sent[8]
    assert "still+there" in sent[3] or "still there" in sent[3]
    assert "long+sentence" in sent[4] or "long sentence" in sent[4]
    assert "over+the+noise" in sent[5] or "over the noise" in sent[5]
    assert idled is None
    assert "lis%C3%A4%C3%A4+testi" in sent[0] or "lisää testi" in sent[0]
    assert "Answer+in+Finnish" in sent[0] or VOICE_LINE_FI in sent[0]
    assert "last+hour" in sent[1] or "last hour" in sent[1]
    assert "Finnish" not in sent[1]
    assert chatter == [2, "waiting", ""]
    assert yes == []
    assert mid_turn == [[{"text": "Checking the logs.", "language": "en"}], "waiting"]
    assert "Run+the+tests" in sent[2] or "Run the tests" in sent[2]
    assert "Jarvis" not in sent[2] and "Hey" not in sent[2]
    assert not_sent == [0, ["Not sent.", "It is on screen."],
                        [0, ["Not sent.", "It is on screen."]]]
    assert 660 not in beeped_off, beeped_off
    assert status == "Speech service unreachable"
    assert mic_stopped == ["live"] and mic_muted == ["ended"]


# Every buffer the page plays, by its length: a "Mm." would be told apart from a reading.
_PLAYED = """
(() => {
  window.__played = [];
  const start = AudioBufferSourceNode.prototype.start;
  AudioBufferSourceNode.prototype.start = function (...args) {
    if (this.buffer) window.__played.push(Math.round(this.buffer.duration * 10) / 10);
    return start.apply(this, args);
  };
})();
"""


@pytest.mark.browser
async def test_voice_mode_answers_sooner_after_the_owner_stops_talking(tmp_path):
    """#3765: the phrase goes to the host early in its ending pause, and that pass is
    dropped when sound comes back; the fast agent is asked as soon as the words come
    back, before the send; more words throw its answer away and the next ask names
    it; the waits are saved. No "Mm." is fetched or played while it answers (#3780).
    #4540: soft sound after the words still gets an early pass, and the whole phrase
    is sent once, marked with it, for the host to reuse its words or hear it whole;
    an early pass that failed has the whole phrase heard once, replacing its line.
    #4541: the words go when the fast agent answers, and words said while it thinks,
    past the second after them, join the phrase."""
    import io
    import wave
    from urllib.parse import parse_qs, urlsplit

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["speech_language"] = "auto"
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        for script in (_NO_RECOGNITION, _FAKE_MICROPHONE, _PLAYED, _TONES):
            await context.add_init_script(script)
        page = await context.new_page()
        log, words, asks, reports, lengths = [], ["Fix the bug."], [], [], []
        # Words for the next phrases, in order, before falling back to `words`.
        script = []
        # Each transcribe request's query (#4540); `host` says whether the host hears
        # the whole phrase after an early pass (`tail`), and how many early passes
        # fail (`fail`).
        queries = []
        host = {"tail": False, "fail": 0}

        def mark(what):
            log.append((what, time.monotonic()))

        async def inject(route):
            mark("sent")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"})

        async def transcribe(route):
            mark("transcribe")
            with wave.open(io.BytesIO(route.request.post_data_buffer)) as posted:
                lengths.append(posted.getnframes() / posted.getframerate())
            query = parse_qs(urlsplit(route.request.url).query)
            queries.append(query)
            if "id" in query and host["fail"]:
                host["fail"] -= 1
                # A 503, which other requests retry: the early pass is asked once.
                await route.fulfill(status=503, content_type="application/json", body="{}")
                return
            if "early_s" in query and not host["tail"]:
                body = json.dumps({"reuse": True, "text": "", "language": "en"})
                await route.fulfill(status=200, content_type="application/json", body=body)
                return
            text = script.pop(0) if script else words[0]
            # Whisper doubts the second "test." (#3817).
            parts = [{"text": text, "unsure": text == "test."}]
            body = json.dumps({"text": text, "language": "en", "segments": parts})
            await route.fulfill(status=200, content_type="application/json", body=body)

        async def heard(route):
            asks.append(json.loads(route.request.post_data))
            mark("ask")
            await asyncio.sleep(pace["seconds"])
            mark("answer")
            body = json.dumps({"say": "On it.", "relay": asks[-1]["text"]})
            await route.fulfill(status=200, content_type="application/json", body=body)

        async def sent(route):
            reports.append(json.loads(route.request.post_data))
            await route.fulfill(status=204)

        async def audio(seconds):
            async def fulfill(route):
                mark(route.request.url.rpartition("/")[2].partition("?")[0])
                await route.fulfill(status=200, body=_silent_wav(seconds),
                                    content_type="audio/wav")
            return fulfill

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.route("**/api/voice/heard", heard)
        await page.route("**/api/voice/sent", sent)
        reading = {"seconds": 0.2}
        pace = {"seconds": 1.5}

        held = []

        async def say(route):
            mark("say")
            if held:
                await held[0].wait()
                with contextlib.suppress(Exception):  # the page gave up on it
                    await route.fulfill(status=200, body=_silent_wav(0.2), content_type="audio/wav")
                return
            await route.fulfill(status=200, body=_silent_wav(reading["seconds"]),
                                content_type="audio/wav")

        await page.route("**/api/speech/say", say)
        await page.route("**/api/voice/filler*", await audio(0.6))
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await _voice_on(page)
        listening = """() => document.querySelector('[data-voice-button]')
            .getAttribute('data-voice-state') === 'listening'"""
        await wait_until(page, "it listens", listening)

        async def count(what):
            return sum(1 for name, _ in log if name == what)

        async def until(what, n, timeout=8.0):
            end = time.monotonic() + timeout
            while await count(what) < n and time.monotonic() < end:
                await asyncio.sleep(0.05)
            assert await count(what) >= n, (what, n, log)

        # One phrase: one pass, made inside the pause; the ask goes before the send.
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("sent", 1)
        first = list(log)
        first_queries = list(queries)
        # Nothing is said at the send (#3799): the first voice is the chat's reply,
        # timed from the phrase's own line in the transcript (#4360).
        await page.evaluate(_TURN + "(['thinking', null])")
        # First only queued behind a busy turn, whose own words then land: not its
        # answer. The phrase's real line comes later (#4360 review).
        rows = """(rows) => {
            const transcript = document.querySelector('.transcript');
            rows.forEach(([role, seq, text, queued]) => {
                const row = document.createElement('div');
                row.id = 'event-' + seq;
                row.className = 'ev ' + role;
                row.dataset.eventSeq = String(seq);
                if (queued) row.dataset.queued = '';
                row.innerHTML = '<div class="ev-text"></div>';
                row.firstChild.textContent = text;
                transcript.appendChild(row);
            });
            transcript.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
        }"""
        await page.evaluate(rows, [["user", 1, "Fix the bug.", True],
                                   ["assistant", 2, "Old turn.", False]])
        await page.wait_for_timeout(700)
        await page.evaluate(rows, [["user", 3, "Fix the bug.", False],
                                   ["assistant", 4, "🔊 Fixed it.", False]])
        await page.evaluate(_TURN + "(['idle', null])")
        await until("say", 1)
        await wait_until(page, "it listens after the answer", listening, timeout=8000)
        played_first = await page.evaluate("__played.slice()")

        # Sound back after 0.5 s of quiet: the early pass is dropped, and the one
        # made in the next pause is the phrase's.
        log.clear()
        await page.evaluate("__mic.pulse(0.5, 400)")
        await page.wait_for_timeout(900)
        await page.evaluate("__mic.pulse(0.5, 400)")
        await until("sent", 1)
        second = [name for name, _ in log]
        await wait_until(page, "it listens again", listening, timeout=8000)
        # The same words again before either line shows (#4360 review): each phrase
        # takes its own line in order, so the second's answer is the second line's.
        twice = [asks[-1]["id"]]
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("sent", 2)
        twice.append(asks[-1]["id"])
        await wait_until(page, "it listens after the same words", listening, timeout=8000)
        said = await count("say")
        await page.evaluate(_TURN + "(['thinking', null])")
        # Both first only queued behind the busy turn, whose words then land: neither
        # phrase is taken, nor timed by those words (#4360 review).
        await page.evaluate(rows, [["user", 17, "Fix the bug.", True],
                                   ["user", 18, "Fix the bug.", True],
                                   ["assistant", 19, "Busy turn.", False]])
        await page.wait_for_timeout(300)
        twice_queued = list(reports)
        await page.evaluate(rows, [["user", 20, "Fix the bug.", False],
                                   ["assistant", 21, "First.", False]])
        await page.wait_for_timeout(300)
        twice_between = len(reports)
        await page.wait_for_timeout(400)
        await page.evaluate(rows, [["user", 22, "Fix the bug.", False],
                                   ["assistant", 23, "Second.", False]])
        await page.wait_for_timeout(300)
        # Only the second answer is read aloud: it is the second phrase's voice, not
        # the first's, whose answer sat on the page unread (#4360 review).
        await page.evaluate(_TURN + "(['idle', null])")
        await until("say", said + 1)
        await wait_until(page, "it listens after the second answer", listening, timeout=8000)
        await page.wait_for_timeout(300)
        twice_reports = list(reports)

        # Two answers with the same words (#4360 review): the first one's reading is
        # stopped by a 🎧 tap before any sound, the second is heard. Only the second
        # phrase is voiced; the first keeps its page-only time.
        button = page.locator("form.inject-form [data-voice-button]")
        same = []
        for n, (line, answer) in enumerate((("Check the oven.", 30), ("Check the door.", 32))):
            words[0] = line
            await page.evaluate("__mic.pulse(0.5, 500)")
            await until("sent", 3 + n)
            same.append(asks[-1]["id"])
            await wait_until(page, "it listens after the check", listening, timeout=8000)
            said = await count("say")
            if not n:
                held.append(asyncio.Event())
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(rows, [["user", answer, line, False],
                                       ["assistant", answer + 1, "Done.", False]])
            await page.evaluate(_TURN + "(['idle', null])")
            await until("say", said + 1)
            if not n:
                await button.click()
                held.pop().set()
            await wait_until(page, "it listens after the answer", listening, timeout=8000)
        await page.wait_for_timeout(300)
        same_voiced = [[r for r in reports if r.get("id") == phrase
                        and "voice" in r.get("timing", {})] for phrase in same]
        same_shown = [[r for r in reports if r.get("id") == phrase and "timing" in r]
                      for phrase in same]

        # More words while the first piece's answer is on its way: thrown away.
        log.clear()
        words[0] = "And the test."
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("ask", 1)
        words[0] = "test."
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("sent", 1)
        await page.wait_for_timeout(500)
        third = [name for name, _ in log]
        third_asks = list(asks)
        played = await page.evaluate("__played.slice()")

        # A slow fast agent (#4541): words said 2 s after the first ones, past the
        # second the send used to wait, still join them; one message goes, after the
        # answer about all of it.
        await wait_until(page, "it listens after the third", listening, timeout=8000)
        log.clear()
        reported = len(reports)
        pace["seconds"] = 4
        words[0] = "Turn on the lights."
        tones_from = await page.evaluate("__tones.length")
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("ask", 1)
        # The "heard" beep came with the words, not after the slow answer (#4901).
        heard_beep = [await page.evaluate(f"__tones.slice({tones_from})"),
                      [name for name, _ in log]]
        await page.wait_for_timeout(2000)
        words[0] = "In the kitchen."
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("sent", 1, timeout=12.0)
        await page.wait_for_timeout(500)
        slow = list(log)
        slow_tones = await page.evaluate(f"__tones.slice({tones_from})")
        slow_sent = [r["text"] for r in reports[reported:] if "how" in r and r["text"]]

        # Sent by hand while the slow agent thinks (#4541): later words are a phrase
        # of their own, never the hand-sent words again.
        await wait_until(page, "it listens after the slow one", listening, timeout=8000)
        log.clear()
        reported = len(reports)
        words[0] = "Open the door."
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("ask", 1)
        await page.locator("#composer-controls button[type=submit]:not(.stop-button)").click()
        await until("sent", 1)
        words[0] = "Close the window."
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("sent", 2, timeout=12.0)
        pace["seconds"] = 1.5
        await page.wait_for_timeout(500)
        by_hand = [(r["text"], r["how"]) for r in reports[reported:] if "how" in r]

        # A sentence's soft end, longer than the pause (#4026): under half the
        # speaker's level but rising and falling as words do, so no pause. The
        # phrase is heard once, whole, and sent once.
        await wait_until(page, "it listens after the hand send", listening, timeout=8000)
        log.clear()
        lengths.clear()
        words[0] = "Close it automatically."
        softly = [[0.15, 150], [0.08, 150]] * 4
        await page.evaluate("steps => __mic.steps(steps)", [[0.5, 500], *softly])
        await until("sent", 1)
        soft = [name for name, _ in log]
        soft_lengths = list(lengths)

        # Rising and falling noise at that level after the words, a radio say, holds
        # the phrase open only 2 s past them, not for its 28 s cap (#4026 review).
        await wait_until(page, "it listens after the soft end", listening, timeout=8000)
        log.clear()
        lengths.clear()
        # The early pass hears the words; the whole phrase would be heard as more.
        script[:] = ["Done."]
        words[0] = "Radio words."
        radio = [[0.15, 150], [0.08, 150]] * 20
        queries.clear()
        reported = len(reports)

        async def first_sent(since):
            # The send's report is posted after the send itself.
            for _ in range(50):
                texts = [r["text"] for r in reports[since:] if "how" in r and r["text"]]
                if texts:
                    return texts[0]
                await page.wait_for_timeout(100)
            return None

        await page.evaluate("steps => __mic.steps(steps)", [[0.5, 500], *radio])
        await until("transcribe", 1)
        await until("sent", 1)
        noisy_lengths = list(lengths)
        radio_queries = list(queries)
        radio_sent = await first_sent(reported)

        # The same radio with more words under it: the host hears the whole phrase,
        # and its words are the ones sent (#4540).
        await wait_until(page, "it listens after the reused radio", listening, timeout=8000)
        log.clear()
        lengths.clear()
        queries.clear()
        host["tail"] = True
        reported = len(reports)
        script[:] = ["Done"]
        words[0] = "Done, and the oven too."
        await page.evaluate("steps => __mic.steps(steps)", [[0.5, 500], *radio])
        await until("sent", 1, timeout=16)
        tail_queries = list(queries)
        tail_sent = await first_sent(reported)
        host["tail"] = False

        # An early pass the host could not answer: it is not retried, and the whole
        # phrase is heard once, naming the early pass it replaces on the bench (#4540).
        await wait_until(page, "it listens after the tail", listening, timeout=8000)
        log.clear()
        lengths.clear()
        queries.clear()
        host["fail"] = 1
        words[0] = "Done."
        await page.evaluate("__mic.pulse(0.5, 500)")
        await until("sent", 1)
        failed_queries = list(queries)
        failed_lengths = list(lengths)

        # Soft words going on past those 2 s (#4026 review): the phrase ends, but
        # the words still coming start the next one, which holds the send back, and
        # both go as one message.
        await wait_until(page, "it listens after the radio", listening, timeout=8000)
        log.clear()
        reported = len(reports)
        script[:] = ["Close it", "automatically."]
        words[0] = "automatically."
        softly = [[0.15, 150], [0.08, 150]] * 14
        await page.evaluate("steps => __mic.steps(steps)", [[0.5, 500], *softly])
        await until("sent", 1)
        long_soft = [name for name, _ in log]
        await page.wait_for_timeout(500)
        # What was really sent; a dropped early ask reports no text.
        long_sent = [r["text"] for r in reports[reported:] if "how" in r and r["text"]]

        # Sound over a reading is only looked at for the name (#5628): nothing is sent.
        await wait_until(page, "it listens after the long soft end", listening, timeout=8000)
        reading["seconds"] = 6
        words[0] = ""
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 A long reply to talk over.'])")
        await wait_until(page, "it reads", """() => document.querySelector(
            '[data-voice-button]').getAttribute('data-voice-state') === 'speaking'""")
        await page.wait_for_timeout(300)
        log.clear()
        lengths.clear()
        await page.evaluate("__mic.pulse(0.5, 500)")
        await page.wait_for_timeout(2000)
        overheard = [name for name, _ in log]
        read_on = await page.evaluate(f"({_VOICE_STATE})()")
        await browser.close()

    times = {name: at for name, at in reversed(first)}
    names = [name for name, _ in first]
    assert names.count("transcribe") == 1 and names.count("ask") == 1
    # The early pass carries its own id, for the bench line a whole phrase may replace,
    # and when the page made it (#4981).
    assert [sorted(q) for q in first_queries] == [["id", "made", "mic", "source"]], first_queries
    # Asked about a second before the send, with the send's own wait unchanged.
    assert times["sent"] - times["ask"] > 0.7
    assert "filler" not in names and 0.6 not in played_first
    assert second.count("transcribe") == 2 and second.count("ask") == 1
    # One line each: the first phrase was timed at the first answer, the second only
    # once its own line and answer came.
    shown_at = [[i for i, r in enumerate(twice_reports) if r.get("id") == phrase and "timing" in r]
                for phrase in twice]
    assert twice[0] != twice[1] and shown_at[0] and shown_at[1], (twice, twice_reports)
    assert shown_at[0][0] < twice_between <= shown_at[1][0], (shown_at, twice_between)
    assert len(twice_queued) <= shown_at[0][0], (twice_queued, twice_reports)
    voiced = [[r for r in twice_reports if r.get("id") == phrase and "voice" in r.get("timing", {})]
              for phrase in twice]
    assert not voiced[0] and voiced[1], (twice, twice_reports)
    assert same_shown[0] and not same_voiced[0] and same_voiced[1], (same, reports)
    assert third.count("ask") == 2 and "filler" not in third
    # The part Whisper doubted is asked about, and sent, marked: the second "test",
    # not the first (#3817).
    doubted = "And the test. [unsure: test.]"
    assert third_asks[-2]["text"] == "And the test." and third_asks[-1]["text"] == doubted
    assert [r["text"] for r in reports if r.get("id") == third_asks[-1]["id"] and "how" in r] == [
        doubted]
    assert third_asks[-1]["drop"] == third_asks[-2]["id"] and not third_asks[-2]["drop"]
    dropped = [r for r in reports if r.get("id") == third_asks[-2]["id"]]
    assert dropped == [{"session_key": "codex:test:sid", "id": third_asks[-2]["id"], "text": None,
                        "how": "not sent: more words followed", "to": ""}]
    timing = [r["timing"] for r in reports if r.get("id") == asks[0]["id"] and "timing" in r]
    # Saved once the answer is on the page, before any voice (so an answer never read
    # aloud is timed too), then again once its voice starts (#4360 review).
    assert len(timing) == 2 and "voice" not in timing[0], timing
    # Its words came from the early pass, as the voice log says beside its time (#4540).
    assert timing[0]["early"] == timing[1]["early"] == "early", timing
    assert timing[0]["shown"] == timing[1]["shown"]
    # The first voice is the chat's reply, after the send.
    assert timing[1]["words"] < timing[1]["sent"] < timing[1]["voice"]
    assert timing[1]["shown"] - timing[1]["pressed"] > 600, timing
    assert "sent" not in overheard and read_on == "speaking", overheard
    assert played.count(0.6) == 0
    # The slow agent: nothing went before the second words; one send of both, after
    # the second ask's answer, the first ask dropped.
    slow_names = [name for name, _ in slow]
    assert slow_names.count("ask") == 2 and slow_names.count("sent") == 1, slow
    assert slow_names.index("sent") > len(slow_names) - 1 - slow_names[::-1].index("answer"), slow
    assert slow_sent == ["Turn on the lights. In the kitchen."], slow
    # #4901: a beep as each phrase's words came back, before any answer, and none more
    # at the send.
    assert 660 in heard_beep[0] and "answer" not in heard_beep[1], heard_beep
    assert slow_tones.count(660) == 2, slow_tones
    assert by_hand == [(None, "not sent: sent by hand meanwhile"),
                       ("Close the window.", "sent")], by_hand
    # The soft end: one pass, the whole 1.7 s of sound and the pause after it.
    assert soft.count("transcribe") == 1 and soft.count("sent") == 1, soft
    assert soft_lengths[0] > 2.0, soft_lengths
    assert reports and any(r.get("text") == "Close it automatically." for r in reports)
    # The radio: cut 2.8 s after the words (with the 0.3 s kept before them), while
    # its 6 s still played; held open it would be over 6 s.
    assert 2.5 < noisy_lengths[-1] < 4.3, noisy_lengths
    # Its soft sound no longer skips the early pass (#4540): the whole phrase follows
    # once, naming the early pass and its clip's length, and the host's "reuse" sends
    # the early pass's words.
    # The radio played on after the phrase ended: what it made next is another phrase.
    assert len(radio_queries) >= 2, radio_queries
    early_id = radio_queries[0]["id"][0]
    assert radio_queries[1]["early"] == [early_id] and "id" not in radio_queries[1]
    assert abs(float(radio_queries[1]["early_s"][0]) - noisy_lengths[0]) < 0.05, (
        radio_queries, noisy_lengths)
    # The early pass goes at 0.3 s of quiet, the phrase ends at 0.8 s (#4923).
    assert noisy_lengths[1] - noisy_lengths[0] > 0.4, noisy_lengths
    # (The radio playing on after it is a phrase of its own, joined to the send.)
    assert radio_sent and radio_sent.startswith("Done."), reports
    # New speech past the early pass: the whole phrase's words are sent.
    assert len(tail_queries) >= 2 and "early_s" in tail_queries[1], tail_queries
    assert tail_sent and tail_sent.startswith("Done, and the oven too."), reports
    # The refused early pass: the whole phrase once more, replacing it.
    assert len(failed_queries) == 2, failed_queries
    assert failed_queries[1]["replaces"] == failed_queries[0]["id"], failed_queries
    assert "early_s" not in failed_queries[1] and failed_lengths[1] > failed_lengths[0]
    # The long soft end: two phrases, one send of both.
    assert long_soft.count("sent") == 1 and long_soft.count("transcribe") >= 2, long_soft
    assert long_sent == ["Close it automatically."], reports[reported:]


@pytest.mark.browser
async def test_voice_mode_for_an_owner_who_always_speaks_finnish(tmp_path):
    """With ``[speech] language = "fi"`` every message asks for a Finnish answer and
    the Finnish voice reads replies, English words and all, and voice mode's own lines
    are Finnish (#3525). A reply clearly in English, such as one to the deck's own
    message, is read with the English voice (#3875). A first phrase spoken while the speech
    service is still loading its model, just started, waits for it and says so, past
    the retries that would otherwise turn voice mode off (#3766). A fragment of English
    under a second is noise, a short answer is not; words that stop mid-thought, by
    the fast agent's MORE or Whisper's "…", wait for the rest, which joins the same
    message (#3934)."""
    import asyncio
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["speech_language"] = "fi"
    wav = _silent_wav()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(_TONES)
        page = await context.new_page()
        await page.clock.install()
        sent, said = [], []
        # Just started: the model loads, and the first phrases fail as it does, more
        # often than the restart retries allow for (#3766).
        host = {"loaded": False, "fail": 4}

        async def inject(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def say(route):
            said.append(json.loads(route.request.post_data))
            await route.fulfill(status=200, body=wav, content_type="audio/wav")

        async def transcribe(route):
            if "replies" in host:
                # Past the replies, a phrase of noise: a probe of a cough hears nothing.
                none = {"text": "", "language": "fi"}
                reply = host["replies"].pop(0) if host["replies"] else none
                body = json.dumps(reply)
                await route.fulfill(status=200, content_type="application/json", body=body)
                return
            if host["fail"]:
                host["fail"] -= 1
                await route.fulfill(status=503, body="{}", content_type="application/json")
                return
            await asyncio.sleep(2.5)  # the model finishing its load
            host["loaded"] = True
            body = json.dumps({"text": "Okay, deploy the pull request.", "language": "fi"})
            await route.fulfill(status=200, content_type="application/json", body=body)

        async def status(route):
            body = json.dumps({"loaded": host["loaded"]})
            await route.fulfill(status=200, content_type="application/json", body=body)

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/say", say)
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.route("**/api/speech/status", status)
        # The fast agent has nothing to say on the quiet turn (#3799).
        await page.route("**/api/voice/narrate", lambda route: route.fulfill(status=204))
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.evaluate("""() => document.querySelector('form.inject-form .voice-control')
            .setAttribute('data-voice-quiet-seconds', '0.5 30')""")
        await _voice_on(page)
        listening = """() => document.querySelector('[data-voice-button]')
            .getAttribute('data-voice-state') === 'listening'"""
        await wait_until(page, "it listens after saying it is on", listening)
        await page.evaluate("""() => {
            window.__shown = [];
            const bubble = document.querySelector('.voice-control .speech-status');
            new MutationObserver(() => window.__shown.push(bubble.textContent))
                .observe(bubble, {childList: true, characterData: true, subtree: true});
        }""")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        for _ in range(250):
            if sent:
                break
            await page.wait_for_timeout(100)
        shown = await page.evaluate("window.__shown")
        # A quiet turn: once its quiet spell is over, the acknowledgement.
        await page.evaluate(_TURN + "(['thinking', null])")
        for _ in range(60):
            if len(said) > 1:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it listens after the acknowledgement", listening)
        await page.evaluate(_TURN + "(['idle', '🔊 Done, the pull request is merged.'])")
        for _ in range(60):
            if len(said) > 2:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it listens after the reply", listening)
        # A turn the page did not start, a wake say, answered in Finnish with English words.
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(
            _TURN + "(['idle', '🔊 Pull request on valmis ja deploy menee läpi.'])")
        for _ in range(60):
            if len(said) > 3:
                break
            await page.wait_for_timeout(100)
        await wait_until(page, "it listens before the fragments", listening)

        async def speak(reply):
            host["replies"] = [reply]
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(400)
            await page.evaluate("__mic.level(0)")
            await page.wait_for_timeout(2500)

        def phrase(text, speech_s=2.0):
            return {"text": text, "language": "fi", "speech_s": speech_s,
                    "segments": [{"text": text, "unsure": False}]}

        await page.evaluate(_TURN + "(['idle', null])")
        before = len(sent)
        await speak(phrase("Peace on you.", 0.7))
        fragment_sent = len(sent) - before
        await speak(phrase("Ei.", 0.5))
        answer_sent = sent[before:]
        # A doubted Finnish fragment is still words, one that reads as neither
        # language or looks English by its shape too, and so is the command "Back."
        # (#3934 review).
        doubted_sent = []
        for word in ("Valmis.", "Odota.", "Ootko?", "Oota!", "Back."):
            await wait_until(page, "it listens before the doubted word", listening)
            before = len(sent)
            await speak({"text": word, "language": "fi", "speech_s": 0.5,
                         "segments": [{"text": word, "unsure": True}]})
            doubted_sent += sent[before:]
        await wait_until(page, "it listens before the unfinished thought", listening)
        relays = {"Meillä on kolme vaihtoehtoa.": True}

        async def fast(route):
            text = json.loads(route.request.post_data)["text"]
            body = {"say": "", "relay": text, **({"more": True} if relays.get(text) else {})}
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps(body))

        await page.route("**/api/voice/heard", fast)
        before = len(sent)
        await speak(phrase("Meillä on kolme vaihtoehtoa."))
        held = len(sent) - before
        await speak(phrase("A on isoin."))
        joined = sent[before:]
        # A cough that goes on past the 2 s check, with no words in it, keeps the
        # held words' six seconds (#3934 review).
        await wait_until(page, "it listens before the cough", listening)
        relays["Toinen asia on."] = True
        before = len(sent)
        tones_held = await page.evaluate("__tones.length")
        await speak(phrase("Toinen asia on."))
        host["replies"] = []
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(2600)
        await page.evaluate("__mic.level(0)")
        await page.wait_for_timeout(300)
        held_through_cough = len(sent) - before
        await page.clock.run_for(6000)
        await page.wait_for_timeout(500)
        coughed = sent[before:]
        held_tones = await page.evaluate(f"__tones.slice({tones_held})")
        await wait_until(page, "it listens before the trailing words", listening)
        before = len(sent)
        tones_trailing = await page.evaluate("__tones.length")
        await speak(phrase("Ja sitten..."))
        trailing_held = len(sent) - before
        # Words that trail off wait for the rest with no "heard" beep yet (#4901).
        trailing_tones = [await page.evaluate(f"__tones.slice({tones_trailing})")]
        await page.clock.run_for(6000)
        await page.wait_for_timeout(500)
        trailing = sent[before:]
        trailing_tones.append(await page.evaluate(f"__tones.slice({tones_trailing})"))
        await browser.close()

    assert "Answer in Finnish" in sent[0]
    # The phrase waited for the model, saying so, and voice mode stayed on.
    assert "Loading speech model…" in shown and "Speech service unreachable" not in shown
    assert "Listening…" in shown[shown.index("Loading speech model…"):]
    # Voice mode's own lines are Finnish too.
    assert said[0] == {"text": "Äänitila päällä.", "language": "fi"}
    assert said[1:4] == [{"text": "Selvä, työn alla.", "language": "fi"},
                         {"text": "Done, the pull request is merged.", "language": "en"},
                         {"text": "Pull request on valmis ja deploy menee läpi.",
                          "language": "fi"}]
    # A fragment of English is not sent; a short answer is (#3934).
    assert fragment_sent == 0
    assert len(answer_sent) == 1 and "Ei." in answer_sent[0]
    # Words that stop mid-thought wait; the rest joins the same message (#3934).
    assert held == held_through_cough == 0
    assert len(doubted_sent) == 5
    said_short = ("Valmis.", "Odota.", "Ootko?", "Oota!", "Back.")
    for message, word in zip(doubted_sent, said_short, strict=True):
        assert word in message
    assert len(coughed) == 1 and "Toinen asia on." in coughed[0]
    # Held for the rest, its words beeped once as they came back, not again at the
    # send (#4901 helper checks).
    assert held_tones.count(660) == 1, held_tones
    assert len(joined) == 1 and "Meillä on kolme vaihtoehtoa. A on isoin." in joined[0]
    assert trailing_held == 0
    assert len(trailing) == 1 and "Ja sitten..." in trailing[0]
    # Then one beep, at the send.
    assert 660 not in trailing_tones[0] and trailing_tones[1].count(660) == 1, trailing_tones


@pytest.mark.browser
async def test_voice_mode_waits_on_the_wake_word_detector(tmp_path, monkeypatch):
    """With `[speech] wake = "detector"` (#3476), a waiting phrase goes to the wake
    word detector first: one it does not wake on is never transcribed, "Hey Jarvis"
    alone beeps and listens untranscribed, saying nothing (#3781), and a phrase with
    words after the wake word is transcribed whole and sent without it, even when
    Whisper misspells the name.
    What Whisper made of a waiting phrase is reported for the wake log.
    In Jarvis mode a reply being read goes on through talk the detector does not
    wake on; "Hey Jarvis" stops it (#3798), sending the words after the name with
    the line saying the reply was not heard in full, or beeping and listening with
    none."""
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    from agentdeck import issue_post

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    # A crowded phone composer, the fullest row #3545 keeps on a 360 px screen: 🎤,
    # 🎧 and an issue chip left of Stop and Send. The waiting bubble wraps into the
    # little room left of 🎧 rather than leaving the screen (#3497).
    chip = issue_post.shown_target("eerovil/agentdeck#3545")
    monkeypatch.setattr(issue_post, "issue_post_target", lambda state, key: chip)
    app.state.templates.env.globals["voice_idle_seconds"] = 5
    app.state.templates.env.globals["voice_wake"] = "detector"
    wav, long = _silent_wav(), _silent_wav(seconds=20)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(_TONES)
        page = await context.new_page()
        await page.clock.install()
        sent, said, woken, transcribed, logged = [], [], [], [], []
        wake_words, wake_langs = [], []
        stalls = []
        # Detector requests refused once each, as a detector the deck cannot ask.
        refusals = []
        found = [{}]
        heard = [""]
        # The last moments sent while a reply is read (#3842), answered apart.
        windows = []
        window_found = [{"woken": False, "score": 0.01, "speech_after": False}]

        async def inject(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def say(route):
            said.append(json.loads(route.request.post_data)["text"])
            body = long if said[-1].startswith(("The tests passed", "Netin")) else wav
            await route.fulfill(status=200, body=body, content_type="audio/wav")

        async def wake(route):
            if "window=1" in route.request.url:
                windows.append(route.request.url)
                await route.fulfill(status=200, content_type="application/json",
                                    body=json.dumps(window_found[-1]))
                return
            woken.append(route.request.url.partition("?id=")[2].partition("&")[0])
            wake_words.append(route.request.url.partition("&word=")[2].partition("&")[0])
            wake_langs.append(route.request.url.partition("&language=")[2].partition("&")[0])
            if refusals:
                await route.fulfill(status=refusals.pop(), body="no detector")
                return
            if stalls:
                await stalls.pop().wait()
                with contextlib.suppress(Exception):  # the page gave up on it
                    await route.fulfill(status=200, content_type="application/json",
                                        body=json.dumps(found[-1]))
                return
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps(found[-1]))

        # Whisper's answers held back until the test lets each go (#4368).
        whisper_stalls = []

        async def transcribe(route):
            transcribed.append(heard[-1])
            if whisper_stalls:
                await whisper_stalls.pop().wait()
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"text": heard[-1], "language": "en", "ms": 250}))

        async def wake_log(route):
            logged.append(json.loads(route.request.post_data))
            await route.fulfill(status=204)

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/say", say)
        await page.route("**/api/speech/wake?*", wake)
        await page.route("**/api/speech/wake-log", wake_log)
        await page.route("**/api/speech/transcribe*", transcribe)
        reports = []

        async def voice_sent(route):
            reports.append(json.loads(route.request.post_data))
            await route.fulfill(status=204)

        await page.route("**/api/voice/sent", voice_sent)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        await button.wait_for(state="visible")
        await _voice_on(page)
        await wait_until(page, "it listens after saying it is on", _LISTENING)
        waiting = f"() => ({_VOICE_STATE})() === 'waiting'"
        bubble = """() => { const s = document.querySelector('.voice-control .speech-status');
            const r = s.getBoundingClientRect();
            return [r.left >= 0 && r.right <= innerWidth, s.scrollWidth <= s.clientWidth,
                    s.hidden ? null : s.textContent]; }"""
        listening_bubble = await page.evaluate(bubble)

        async def say_phrase(answer, text="", settle=1500, hold=500):
            found.append(answer)
            heard.append(text)
            asked = len(woken)
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(hold)
            await page.evaluate("__mic.level(0)")
            for _ in range(40):
                if len(woken) > asked:
                    break
                await page.wait_for_timeout(100)
            await page.wait_for_timeout(settle)

        await _pick(page, "jarvis")
        await wait_until(page, "it waits for the wake word", waiting)
        on_screen = await page.evaluate(bubble)
        await say_phrase({"woken": False, "score": 0.01, "speech_after": False})
        chatter = [len(woken), list(transcribed), len(sent), await page.evaluate(
            f"({_VOICE_STATE})()")]
        quiet = [len(said), await page.evaluate("__tones.length")]
        await say_phrase({"woken": True, "score": 0.98, "speech_after": False}, settle=0)
        # At once, not after the second a message waits for more words (#3793).
        await wait_until(page, "it listens after the wake word", _LISTENING, timeout=600)
        bare = [list(transcribed), said[quiet[0]:],
                await page.evaluate(f"__tones.slice({quiet[1]})")]

        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits again", waiting)
        await say_phrase({"woken": True, "score": 0.97, "speech_after": True},
                         "Hey, Jarvis. Run the tests.")
        await wait_until(page, "the words after it were sent", waiting, timeout=5000)
        for _ in range(40):
            if sent:
                break
            await page.wait_for_timeout(100)

        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits once more", waiting)
        await say_phrase({"woken": True, "score": 0.91, "speech_after": True},
                         "Hey Travis, check the logs.")
        for _ in range(40):
            if len(sent) > 1:
                break
            await page.wait_for_timeout(100)
        named, logs, words = list(woken), list(logged), list(transcribed)

        # Jarvis mode, reading a reply: talk the detector does not wake on goes
        # untranscribed and the reading goes on (#3798).
        speaking = f"() => ({_VOICE_STATE})() === 'speaking'"
        await _pick(page, "jarvis")
        await wait_until(page, "it waits in Jarvis mode", waiting)

        async def read(reply):
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + f"(['idle', {json.dumps(reply)}])")
            # Not the short "Got it" still read for the message sent before.
            for _ in range(40):
                if said[-1] == reply[2:]:
                    break
                await page.wait_for_timeout(100)
            await page.wait_for_timeout(300)
            await wait_until(page, "it reads the reply", speaking)

        await read("🔊 The tests passed and the branch is merged.")
        heard_before = len(transcribed)
        await say_phrase({"woken": False, "score": 0.02, "speech_after": False}, "Nice day.")
        read_on = [len(woken) - len(named), transcribed[heard_before:],
                   await page.evaluate(f"({_VOICE_STATE})()")]
        await say_phrase({"woken": True, "score": 0.96, "speech_after": True},
                         "Hey Jarvis, what changed?", settle=0)
        for _ in range(40):
            if len(sent) > 2:
                break
            await page.wait_for_timeout(100)
        # With nothing after the name it beeps and listens.
        await read("🔊 The tests passed once more.")
        tones = await page.evaluate("__tones.length")
        await say_phrase({"woken": True, "score": 0.98, "speech_after": False}, settle=0)
        await wait_until(page, "the name alone stops it and listens", _LISTENING, timeout=2000)
        alone = [transcribed[heard_before:], await page.evaluate(f"__tones.slice({tones})")]

        # Talk the reading drowns (#3842): the detector also hears the last moments
        # every 0.4 s, and the reading goes on while none wakes. One that wakes stops
        # it at once, and the next phrase goes straight to Whisper and is sent.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits in Jarvis mode again", waiting)
        await read("🔊 The tests passed a third time.")
        seen = len(windows)
        for _ in range(60):
            if len(windows) > seen + 1:
                break
            await page.wait_for_timeout(100)
        read_through = [len(windows) > seen + 1, await page.evaluate(f"({_VOICE_STATE})()")]
        window_found.append({"woken": True, "score": 0.97, "speech_after": False})
        # The reading falls silent and the woken listener waits for the message: what
        # is said now is the message, heard by that same listener (#4360 review).
        await wait_until(page, "a waking window stops the reading", """() =>
            document.querySelector('.voice-control .speech-status').textContent
            === 'Listening…'""", timeout=3000)
        asked, before = len(woken), len(sent)
        heard.append("Deploy it.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        for _ in range(60):
            if len(sent) > before:
                break
            await page.wait_for_timeout(100)
        after_window = [len(woken) - asked, transcribed[-1], len(sent) - before]
        deployed = sent[-1].replace("+", " ") if sent else ""
        # Its answer on the page times it, the speech service's own time included
        # (#4360 review): a phrase after a waking window is timed as any other.
        await page.evaluate("""() => {
            const transcript = document.querySelector('.transcript');
            [['user', 900, 'Deploy it.'], ['assistant', 901, 'Deploying.']].forEach(
                ([role, seq, text]) => {
                    const row = document.createElement('div');
                    row.id = 'event-' + seq;
                    row.className = 'ev ' + role;
                    row.dataset.eventSeq = String(seq);
                    row.innerHTML = '<div class="ev-text"></div>';
                    row.firstChild.textContent = text;
                    transcript.appendChild(row);
                });
            transcript.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
        }""")
        for _ in range(30):
            if any("timing" in r for r in reports):
                break
            await page.wait_for_timeout(100)
        window_timing = [r["timing"] for r in reports if "timing" in r]
        # A waking window with nothing said after it was the name alone: a beep, and
        # it listens.
        window_found.append({"woken": False, "score": 0.01, "speech_after": False})
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits in Jarvis mode a last time", waiting)
        await read("🔊 The tests passed a fourth time.")
        tones = await page.evaluate("__tones.length")
        window_found.append({"woken": True, "score": 0.97, "speech_after": False})
        await wait_until(page, "the window's name alone stops it and listens", _LISTENING,
                         timeout=5000)
        name_alone = [await page.evaluate(f"__tones.slice({tones})"), len(sent) - before]

        # The deck stalls on the detector's answer for "Hey Jarvis" (#3969): the
        # bubble says it waits for the deck, the phrase unanswered for 30 s is asked
        # again, and the words after the name are sent once.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits before the stall", waiting)
        status = _BUBBLE
        stalled = asyncio.Event()
        stalls.append(stalled)
        before = len(sent)
        found.append({"woken": True, "score": 0.97, "speech_after": True})
        heard.append("Hey Jarvis, ship the fix.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        await wait_until(page, "it says it waits for the deck",
                         f"() => {status} === 'Still making out your words…'", timeout=10000)
        await page.clock.fast_forward(30000)
        await wait_until(page, "it says the deck did not answer",
                         f"() => {status} === 'No answer from the deck · trying again…'")
        stalled.set()
        for _ in range(60):
            if len(sent) > before:
                break
            await page.wait_for_timeout(100)
        await page.wait_for_timeout(2000)
        after_stall = [len(sent) - before, sent[-1].replace("+", " ") if sent else ""]

        # As the deck answers "Hey Jarvis" now (#4788): its phrase is never heard as
        # words, which Whisper wrote as "Hate armies!" and sent; it listens, with the
        # listening beep after the phrase. A detector that cannot answer does the same.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for the name only", waiting)
        before, heard_before = len(sent), len(transcribed)
        tones = await page.evaluate("__tones.length")
        await say_phrase({"woken": True, "score": 0.97, "speech_after": True,
                          "name_only": True}, "Hate armies!", settle=0)
        await wait_until(page, "the name only listens", _LISTENING, timeout=5000)
        await page.wait_for_timeout(1500)
        name_only = [len(sent) - before, len(transcribed) - heard_before,
                     await page.evaluate(f"__tones.slice({tones})")]
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for the unanswered name", waiting)
        before, heard_before = len(sent), len(transcribed)
        tones = await page.evaluate("__tones.length")
        refusals.append(422)
        await say_phrase({}, "Hate armies!", settle=0)
        await wait_until(page, "the unanswered name listens", _LISTENING, timeout=5000)
        await page.wait_for_timeout(1500)
        unanswered = [len(sent) - before, len(transcribed) - heard_before,
                      await page.evaluate(f"__tones.slice({tones})")]
        # "Hey Jarvis" and a sentence in the same breath (#4804): the phrase is heard
        # as words and sent without the name.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for the name and a sentence", waiting)
        before, heard_before = len(sent), len(transcribed)
        await say_phrase({"woken": True, "score": 0.97, "speech_after": True,
                          "name_only": True}, "Hey Jarvis, what did the last task do?",
                         hold=3000)
        for _ in range(60):
            if len(sent) > before:
                break
            await page.wait_for_timeout(100)
        sentence = [len(sent) - before, len(transcribed) - heard_before,
                    sent[-1].replace("+", " ") if len(sent) > before else ""]
        # As long, with the name misspelt (#4825: "Ei Charmis, …" lost 14 s of words):
        # a sentence's worth of words is the message, sent without the misspelt name.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for the misspelt name", waiting)
        before, heard_before = len(sent), len(transcribed)
        await say_phrase({"woken": True, "score": 0.64, "speech_after": True,
                          "name_only": True}, "Ei Charmis, add it to the deck chat list.",
                         hold=3000)
        for _ in range(60):
            if len(sent) > before:
                break
            await page.wait_for_timeout(100)
        misspelt = [len(sent) - before, len(transcribed) - heard_before,
                    sent[-1].replace("+", " ") if len(sent) > before else ""]
        # Only a word spelt close to the name is cut: one of the owner's ("Okay,",
        # "No,") stays, with or without a mark after the name (#4825 helpers).
        opening = await page.evaluate("""() => [
            'Okay, add it to the deck chat list.', 'No, cancel that thing now please',
            'Hei Harvis add it to the list now', 'Ei Charmis, voisit lisätä listalle nyt.',
            'Harvest.', '. Ei Charmis, add it now', '... -- -- ...'
            ].map((text) => window.agentdeckVoiceMode.misheardName(text))""")
        # As long, but its words lack the name: the name and noise, misheard. Nothing
        # is sent, and it listens with the beep after the phrase.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for the long name", waiting)
        before, heard_before = len(sent), len(transcribed)
        tones = await page.evaluate("__tones.length")
        said_before = len(said)
        await say_phrase({"woken": True, "score": 0.97, "speech_after": True,
                          "name_only": True}, "Harvest.", settle=0, hold=3000)
        await wait_until(page, "the long name listens", _LISTENING, timeout=5000)
        await page.wait_for_timeout(1500)
        misheard = [len(sent) - before, len(transcribed) - heard_before,
                    await page.evaluate(f"__tones.slice({tones})"), said[said_before:]]
        # As long, but Silero heard no speech after the name: the name alone.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for the name and noise", waiting)
        before, heard_before = len(sent), len(transcribed)
        await say_phrase({"woken": True, "score": 0.97, "speech_after": False,
                          "name_only": True}, "Harvest.", settle=0, hold=3000)
        await wait_until(page, "the name and noise listens", _LISTENING, timeout=5000)
        await page.wait_for_timeout(1500)
        noise_after = [len(sent) - before, len(transcribed) - heard_before]
        await page.clock.fast_forward(31000)

        # A page whose voice control names "alexa" asks the detector for that word,
        # says so while it waits, and sends the words after it without the name. The
        # host confirmed the name by hearing it (#4372) and sends its words along, so
        # the phrase is not transcribed a second time.
        await page.evaluate("""() => document.querySelector('.voice-control')
            .setAttribute('data-voice-wake-word', 'alexa')""")
        await wait_until(page, "it waits", waiting, timeout=8000)
        before, asked, heard_before = len(sent), len(wake_words), len(transcribed)
        found.append({"woken": True, "score": 0.97, "speech_after": True, "heard": {
            "text": "Alexa, turn the oven off.", "language": "en", "speech_s": 1.4,
            "segments": []}})
        heard.append("Not asked again.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        for _ in range(60):
            if len(sent) > before:
                break
            await page.wait_for_timeout(100)
        alexa = [wake_words[asked:], len(sent) - before, sent[-1].replace("+", " ") if sent else "",
                 len(transcribed) - heard_before, wake_langs[asked:]]
        alexa_from = asked
        await page.clock.fast_forward(6000)
        await wait_until(page, "it waits for Alexa", waiting, timeout=8000)
        alexa_hint = await page.evaluate(status)
        # Its own reading heard back (#4368): once "Alexa" stops the kitchen's
        # reading, the reading heard back with a word Whisper wrote another way is not
        # sent.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for Alexa again", waiting, timeout=8000)
        reply = "🔊 Netin tulokset eivät antaneet tämän hetken lämpötilaa ollenkaan."
        await read(reply)
        before = len(sent)
        window_found.append({"woken": True, "score": 1.0, "speech_after": True})
        await wait_until(page, "a window wake stops its reading",
                         f"() => ({_VOICE_STATE})() !== 'speaking'", timeout=3000)
        heard.append("Netin tuokset eivät antaneet tämän hetken lämpötilaa.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        for _ in range(30):
            if transcribed[-1] == heard[-1]:
                break
            await page.wait_for_timeout(100)
        await page.wait_for_timeout(2500)
        own_echo = [transcribed[-1] == heard[-1], len(sent) - before]
        # A window wake over a reading whose name Whisper misspelt (#4825 review): a
        # sentence is sent without the misspelt call, and a word alone was the name, so
        # nothing is sent and it listens.
        over_reading = []
        for words_heard in ("Ei Alexus, add it to the deck chat list.", "Alexus."):
            await page.clock.fast_forward(31000)
            await wait_until(page, "it waits to read again", waiting, timeout=8000)
            await read("🔊 Netin mukaan huomenna on pilvistä ja tuulista koko päivän.")
            before, reported = len(sent), len(reports)
            window_found.append({"woken": True, "score": 1.0, "speech_after": True})
            await wait_until(page, "a window wake stops the reading", """() =>
                document.querySelector('.voice-control .speech-status').textContent
                === 'Listening…'""", timeout=3000)
            heard.append(words_heard)
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(500)
            await page.evaluate("__mic.level(0)")
            for _ in range(40):
                if len(sent) > before:
                    break
                await page.wait_for_timeout(100)
            over_reading.append([len(sent) - before,
                                 sent[-1].replace("+", " ") if len(sent) > before else "",
                                 await page.evaluate(f"({_VOICE_STATE})()"),
                                 [(r.get("dropped"), r.get("why")) for r in reports[reported:]
                                  if "dropped" in r]])

        # A kiosk's night (#4368): from its first minute nothing nobody tapped for
        # hears anything — not a reading that started before it — so talk in the room
        # goes to neither the detector nor Whisper; it rests rather than waiting, a tap
        # on 🎤 still listens, and it waits for the name again once the night is over.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits before the night", waiting, timeout=8000)
        await page.evaluate("""() => {
            const at = new Date(), pad = n => String(n).padStart(2, '0');
            const hhmm = m => pad(Math.floor(m / 60) % 24) + ':' + pad(m % 60);
            const now = at.getHours() * 60 + at.getMinutes() + 1440;
            document.querySelector('.voice-control').setAttribute(
                'data-voice-quiet-hours', hhmm(now + 1) + '-' + hhmm(now + 61));
        }""")
        window_found.append({"woken": False, "score": 0.01, "speech_after": False})
        await read("🔊 Netin mukaan ilta on kirkas ja yöllä pakastaa reilusti.")
        await page.clock.fast_forward(61000)
        window_found.append({"woken": True, "score": 1.0, "speech_after": True})
        heard.append("Alexa, sammuta valot.")
        found.append({"woken": True, "score": 1.0, "speech_after": True})
        asked, heard_before, seen = len(woken), len(transcribed), len(windows)
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(1500)
        await page.evaluate("__mic.level(0)")
        await page.wait_for_timeout(1500)
        into_night = [len(woken) - asked, len(transcribed) - heard_before,
                      len(windows) - seen, await page.evaluate(f"({_VOICE_STATE})()")]
        mic = page.locator("form.inject-form [data-voice-mic]")
        await mic.click()
        await wait_until(page, "a tap listens", _LISTENING, timeout=3000)
        await page.clock.fast_forward(6000)
        resting = f"() => ({_VOICE_STATE})() === 'resting'"
        await wait_until(page, "the night rests", resting, timeout=3000)
        night_line = await page.evaluate(_BUBBLE)
        asked, heard_before, tones = len(woken), len(transcribed), await page.evaluate(
            "__tones.length")
        heard.append("Alexa, what time is it?")
        found.append({"woken": True, "score": 1.0, "speech_after": True})
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        await page.wait_for_timeout(1500)
        night = [len(woken) - asked, len(transcribed) - heard_before,
                 await page.evaluate(f"({_VOICE_STATE})()")]
        await mic.click()
        await wait_until(page, "a tap at night listens", _LISTENING, timeout=3000)
        night_tap = await page.evaluate(f"__tones.slice({tones})")
        # The reply to that tap is read aloud, and nothing listens over it either.
        asked, heard_before, seen = len(woken), len(transcribed), len(windows)
        await read("🔊 Netin mukaan huomenna sataa lunta koko päivän.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(1500)
        await page.evaluate("__mic.level(0)")
        await page.wait_for_timeout(1500)
        night_read = [len(woken) - asked, len(transcribed) - heard_before,
                      len(windows) - seen, await page.evaluate(f"({_VOICE_STATE})()")]
        await mic.click()
        await page.clock.fast_forward(6000)
        await wait_until(page, "it rests again", resting, timeout=3000)
        await page.clock.fast_forward(61 * 60000)
        await wait_until(page, "the morning waits for the name", waiting, timeout=3000)

        # The next evening "Alexa, sammuta valot" is said a moment before the night,
        # and Whisper's words for it come back after it starts: not sent (#4368).
        await page.evaluate("""() => {
            const at = new Date(), pad = n => String(n).padStart(2, '0');
            const hhmm = m => pad(Math.floor(m / 60) % 24) + ':' + pad(m % 60);
            const now = at.getHours() * 60 + at.getMinutes() + 1440;
            document.querySelector('.voice-control').setAttribute(
                'data-voice-quiet-hours', hhmm(now + 30) + '-' + hhmm(now + 90));
        }""")
        let_go = asyncio.Event()
        whisper_stalls.append(let_go)
        before, heard_before = len(sent), len(transcribed)
        found.append({"woken": True, "score": 1.0, "speech_after": True})
        heard.append("Alexa, sammuta valot.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate("__mic.level(0)")
        for _ in range(40):
            if len(transcribed) > heard_before:
                break
            await page.wait_for_timeout(100)
        asked_evening = len(transcribed) - heard_before
        # The clock turns 21:00 while Whisper works: no timer of the listener's is
        # let run, so only the night itself can stop the answer.
        await page.evaluate("""() => {
            const at = new Date(), pad = n => String(n).padStart(2, '0');
            const hhmm = m => pad(Math.floor(m / 60) % 24) + ':' + pad(m % 60);
            const now = at.getHours() * 60 + at.getMinutes() + 1440;
            document.querySelector('.voice-control').setAttribute(
                'data-voice-quiet-hours', hhmm(now) + '-' + hhmm(now + 60));
        }""")
        let_go.set()
        for _ in range(30):
            if len(sent) > before:
                break
            await page.wait_for_timeout(100)
        late_answer = [asked_evening, len(sent) - before]

        # A page that waits for the name when the night starts goes to rest at its
        # first minute, by its own timer, and hears nothing after (#4368).
        await page.evaluate("""() => {
            const at = new Date(), pad = n => String(n).padStart(2, '0');
            const hhmm = m => pad(Math.floor(m / 60) % 24) + ':' + pad(m % 60);
            const now = at.getHours() * 60 + at.getMinutes() + 1440;
            document.querySelector('.voice-control').setAttribute(
                'data-voice-quiet-hours', hhmm(now + 2) + '-' + hhmm(now + 62));
        }""")
        await mic.click()
        await wait_until(page, "a tap listens before the night", _LISTENING, timeout=3000)
        await page.clock.fast_forward(6000)
        await wait_until(page, "it waits before the night falls", waiting, timeout=8000)
        await page.clock.fast_forward(121000)
        await wait_until(page, "the night puts the waiting page to rest", resting, timeout=3000)
        asked, heard_before = len(woken), len(transcribed)
        found.append({"woken": True, "score": 1.0, "speech_after": True})
        heard.append("Alexa, sammuta valot.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(1500)
        await page.evaluate("__mic.level(0)")
        await page.wait_for_timeout(1500)
        fell_asleep = [len(woken) - asked, len(transcribed) - heard_before,
                       await page.evaluate(f"({_VOICE_STATE})()"), await page.evaluate(_BUBBLE)]
        await browser.close()

    assert listening_bubble == [True, True, "Listening…"]
    assert on_screen == [True, True, None]
    assert chatter == [1, [], 0, "waiting"]
    assert bare == [[], [], [880]]
    woken, logged, transcribed = named, logs, words
    assert transcribed == ["Hey, Jarvis. Run the tests.", "Hey Travis, check the logs."]
    assert "Run+the+tests" in sent[0] or "Run the tests" in sent[0]
    assert "Jarvis" not in sent[0]
    assert "check+the+logs" in sent[1] or "check the logs" in sent[1]
    assert read_on == [1, [], "speaking"]
    assert alone == [["Hey Jarvis, what changed?"], [880]]
    assert read_through == [True, "speaking"]
    assert after_window == [0, "Deploy it.", 1] and "Deploy it" in deployed
    assert window_timing and window_timing[0].get("stt") == 250, window_timing
    assert name_alone == [[880], 1]
    assert after_stall[0] == 1 and "ship the fix" in after_stall[1]
    assert name_only == [0, 0, [880]] and unanswered == [0, 0, [880]]
    assert sentence[:2] == [1, 1] and "what did the last task do" in sentence[2]
    assert "Jarvis" not in sentence[2]
    assert misspelt[:2] == [1, 1] and "add it to the deck chat list" in misspelt[2]
    assert "Charmis" not in misspelt[2]
    assert opening == ["Okay, add it to the deck chat list.", "No, cancel that thing now please",
                       "add it to the list now", "voisit lisätä listalle nyt.", None,
                       "add it now", None]
    # It says it did not catch the words, then listens (#4825).
    assert misheard == [0, 1, [880], ["I did not catch that.", "Please say it again."]]
    assert noise_after == [0, 0]
    assert alexa_hint is None
    assert alexa[0] and set(alexa[0]) == {"alexa"} and alexa[1] == 1
    assert "oven off" in alexa[2] and "Alexa" not in alexa[2] and alexa[3] == 0
    # The host hears it with the language of the last words, as any phrase (#4372).
    assert alexa[4] == ["en"] and wake_langs[0] == ""
    assert own_echo == [True, 0]
    assert over_reading[0][0] == 1 and "add it to the deck chat list" in over_reading[0][1]
    assert "Alexus" not in over_reading[0][1]
    assert over_reading[0][3] == []
    assert over_reading[1] == [0, "", "listening", [("Alexus.", "the name alone, misheard")]]
    assert night_line.startswith("Quiet until ") and "tap 🎤 to talk" in night_line
    assert night == [0, 0, "resting"]
    assert night_tap[:1] == [880]
    assert into_night == [0, 0, 0, "speaking"]
    assert night_read == [0, 0, 0, "speaking"]
    assert late_answer == [1, 0]
    assert fell_asleep[:3] == [0, 0, "resting"] and fell_asleep[3].startswith("Quiet until ")
    # Every other page asks for its own word without naming it.
    assert set(wake_words[:alexa_from]) == {""} and set(wake_words[alexa_from:]) == {"alexa"}
    cut = sent[2].replace("+", " ") if len(sent) == 9 else ""
    assert "what changed" in cut and "Jarvis" not in cut and "had not heard" in cut
    # Each phrase is named, and Whisper's words for the woken ones are logged.
    assert len(set(woken)) == 4 and all(woken)
    phrases = [entry for entry in logged if "id" in entry]
    assert [(entry["id"], entry["matched"], entry["detected"]) for entry in phrases] == [
        (woken[2], True, True), (woken[3], False, True)
    ]
    # Each spell of waiting is logged as it starts and stops, for the report's hours.
    # A fourth may have started after the last message.
    spells = [(entry["waiting"], entry["spell"]) for entry in logged if "waiting" in entry][:6]
    assert [state for state, _ in spells] == ["start", "stop"] * 3
    assert len({spell for _, spell in spells}) == 3
    assert all(spells[i][1] == spells[i + 1][1] for i in range(0, 6, 2))


@pytest.mark.browser
async def test_voice_mode_drops_a_misspelt_name_and_ends_noise(tmp_path):
    """A phrase the detector woke on whose name Whisper misspelt, or wrote twice, is the
    name alone: it listens and sends nothing (#4645). "Ei tarvis", "no need" in Finnish,
    is words. Called again while it listens, the name is no part of the message. Noise as
    loud as talk ends a phrase once the host hears no speech in its last moments, and a
    host that cannot tell leaves the phrase to its level. While listening for a message,
    a pause with sound in it asks the host first (#4789): words under the road noise's
    level keep the phrase going, a "no" with audio after its window asks about that,
    and a host too slow to answer leaves the pause to the level.

    What the host answers goes by the check's own audio or count, never by when the test
    comes round to change it: a busy page asks once more meanwhile (#6360)."""
    import asyncio
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["voice_idle_seconds"] = 5
    app.state.templates.env.globals["voice_wake"] = "detector"
    wav = _silent_wav()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        page = await context.new_page()
        await page.clock.install()
        sent, heard, talks, wakes, clips = [], [""], [], [], []
        # `yes` is how many tail checks (2 s clips) hear speech before the rest hear none;
        # None is no limit.
        talk = {"status": 200, "speech": True, "delay": 0, "yes": None}
        silent = []

        async def inject(route):
            sent.append((route.request.post_data or "").replace("+", " "))
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def answer(route, body, status=200):
            await route.fulfill(status=status, content_type="application/json",
                                body=json.dumps(body))

        async def wake(route):
            body = route.request.post_data_buffer
            wakes.append((len(body) - 44) / int.from_bytes(body[28:32], "little"))
            await answer(route, {"woken": True, "score": 0.98, "speech_after": True})

        async def transcribe(route):
            body = route.request.post_data_buffer
            clips.append((len(body) - 44) / int.from_bytes(body[28:32], "little"))
            await answer(route, {"text": heard[-1], "language": "en", "ms": 100})

        async def on_talk(route):
            body = route.request.post_data_buffer
            talks.append((len(body) - 44) / int.from_bytes(body[28:32], "little"))
            # Whether a pause check heard no sound past its first 80 ms, just under the one
            # chunk before the pause: a word ending inside the pause is sound to ask about.
            second = int.from_bytes(body[28:32], "little")
            silent.append(_peak(body[44 + (second * 2 // 25 & ~1):]) < 50)
            speech = talk["speech"]
            if talk["yes"] is not None and talks[-1] > 1.5:
                talk["yes"] -= 1
                speech = talk["yes"] >= 0
            if talk["delay"]:
                await asyncio.sleep(talk["delay"])
            await answer(route, {"speech": speech}, talk["status"])

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/say", lambda route: route.fulfill(
            status=200, body=wav, content_type="audio/wav"))
        await page.route("**/api/speech/wake?*", wake)
        await page.route("**/api/speech/wake-log", lambda route: route.fulfill(status=204))
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.route("**/api/speech/talk", on_talk)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await _voice_on(page)
        await wait_until(page, "it listens after saying it is on", _LISTENING)
        waiting = f"() => ({_VOICE_STATE})() === 'waiting'"

        async def wait_for_name():
            await _pick(page, "jarvis")
            await page.clock.fast_forward(31000)
            await wait_until(page, "it waits for the name", waiting, timeout=8000)

        async def say(text, ms=500):
            heard.append(text)
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(ms)
            await page.evaluate("__mic.level(0)")

        async def sends(count):
            for _ in range(60):
                if len(sent) >= count:
                    return
                await page.wait_for_timeout(100)

        for name in ["Charvis.", "Hey, Tarvis.", "Hey Charbis.", "Ei, Jarvis.",
                     "Hey, Jarvis. Hey, Jarvis."]:
            await wait_for_name()
            await say(name)
            await wait_until(page, f"{name} listens", _LISTENING, timeout=5000)
        none_sent = len(sent)

        await wait_for_name()
        await say("Ei Jarvis, aja testit.")
        await sends(1)
        await wait_for_name()
        await say("Ei tarvis.")
        await sends(2)
        await _listen_on(page)
        await wait_until(page, "it listens", _LISTENING, timeout=8000)

        # Open listening: the name alone sends nothing, and around words it is left out.
        await page.wait_for_timeout(300)
        await say("Hey Jarvis.")
        await page.wait_for_timeout(2800)
        for name in ["Hey, Tarvis.", "Ei, Jarvis.", "Jarvis."]:
            await say(name)
            await page.wait_for_timeout(2800)
        called = len(sent)
        # Around words every spelling of the call goes; the name as a word stays.
        calls = ["Hey Tarvis, aja testit.", "Ei, Jarvis. Aja lintti.", "Aja ajuri, hei Charbis."]
        for count, words in enumerate([*calls, "Jarvis on rikki.", "Ei Jarvis vaan toinen."], 3):
            await say(words)
            await sends(count)
            await wait_until(page, f"it listens after {words}", _LISTENING, timeout=8000)
            await page.wait_for_timeout(300)
        around = [text.split('name="message"', 1)[1].strip().split("\r\n")[0] for text in sent[2:]]
        del sent[2:]
        await say("Löytyykö mitään? Hey, Jarvis. Hey Jarvis.")
        await sends(3)

        # Noise as loud as the words goes on: while the host hears speech the phrase
        # goes on too, and once it hears none it ends and its words are sent.
        await wait_for_name()
        asked, woke_before = len(talks), len(wakes)
        heard.append("Hey Jarvis, odota.")
        talk["yes"] = 2
        await page.evaluate("__mic.level(0.5)")
        await _until(page, "two checks heard speech",
                     lambda: sum(seconds > 1.5 for seconds in talks[asked:]) >= 2, 12000)
        kept_open = [len(wakes) - woke_before, len(sent)]
        await sends(4)
        talk["yes"] = None
        ended = len(wakes) - woke_before
        # What came after the check, and 0.6 s before it, is the next phrase's: a word
        # that starts as the check runs is whole there.
        clip = wakes[-1]
        heard.append("")
        await page.evaluate("__mic.level(0)")

        # A host that cannot say leaves the phrase alone, and is not asked again in it.
        talk["status"] = 503
        await wait_for_name()
        asked, woke_before = len(talks), len(wakes)
        heard.append("Hey Jarvis, jatka.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(6500)
        # Read before the silence: a slow page's phrase can end before that call is back.
        left = [len(talks) - asked, len(wakes) - woke_before]
        await page.evaluate("__mic.level(0)")
        await sends(5)
        before_pauses = list(talks)
        await _listen_on(page)

        # Listening for a message, quiet words under the noise's level are no pause
        # while the host hears speech in them (#4789); plain silence ends unasked.
        await wait_until(page, "it listens after jatka", _LISTENING, timeout=8000)
        talk.update(status=200, speech=True)
        asked = len(talks)
        heard.append("Wayfinder kartan tämän päivän tilanne.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(400)
        await page.evaluate("__mic.level(0.02)")
        # Pause checks only: past 3 s the #4645 tail check (2 s clips) asks too.
        def pause_checks():
            return [quiet for seconds, quiet in zip(talks[asked:], silent[asked:], strict=True)
                    if seconds < 1.5]
        await _until(page, "two pause checks heard speech",
                     lambda: len(pause_checks()) >= 2, 12000)
        soft_open = len(sent)
        # The last words and the silence after them, by the audio clock.
        await page.evaluate("__mic.steps([[0.5, 300]])")
        await sends(6)
        one_message = [len(sent), any(pause_checks())]
        talk["speech"] = False

        # A slow "no" has more audio after its window: it asks about that, three times
        # at most, then ends with all of it. In a room just under the line, quieter
        # words after the window are under a new phrase's line too: they are this
        # phrase's, not lost before the next one.
        await wait_until(page, "it listens again", _LISTENING, timeout=8000)
        await page.evaluate("__mic.level(0.006)")
        await page.wait_for_timeout(3300)
        talk["delay"] = 0.3
        asked, transcribed = len(talks), len(clips)
        heard.append("Kolme kertaa.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(400)
        await page.evaluate("__mic.level(0.012)")
        await sends(7)
        rounds = len(talks) - asked
        await page.wait_for_timeout(1000)
        await page.evaluate("__mic.level(0)")
        kept = [clips[transcribed:], len(sent)]

        # An answer not back in time ends the pause as the level would have.
        await wait_until(page, "it listens once more", _LISTENING, timeout=8000)
        talk["delay"] = 1.5
        asked = len(talks)
        heard.append("Hidas palvelu.")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(400)
        await page.evaluate("__mic.level(0.02)")
        await sends(8)
        timed_out = len(talks) - asked
        await page.evaluate("__mic.level(0)")
        await browser.close()

    assert none_sent == 0
    assert "aja testit" in sent[0] and "Ei" not in sent[0] and "Jarvis" not in sent[0]
    assert "Ei tarvis" in sent[1]
    assert called == 2
    assert around == ["aja testit.", "Aja lintti.", "Aja ajuri,", "Jarvis on rikki.",
                      "Ei Jarvis vaan toinen."]
    assert "Löytyykö mitään?" in sent[2] and "Jarvis" not in sent[2]
    assert kept_open == [0, 3] and ended == 1
    # The check that ended it ran 1.5 s after the two that did not, at 3 and 4.5 s.
    assert 5.2 <= clip <= 5.8, clip
    assert "odota" in sent[3]
    # A pause check (under 1.5 s) comes here only when a busy page lost sound in a phrase.
    assert all(1.9 <= seconds <= 2.2 for seconds in before_pauses if seconds > 1.5), before_pauses
    assert left == [1, 0] and "jatka" in sent[4]
    # Two or more pause checks heard speech, nothing went meanwhile, and the silence
    # after the last words ended the phrase without one more.
    assert soft_open == 5
    assert one_message == [6, False], one_message
    assert "Wayfinder kartan tämän päivän tilanne." in sent[5]
    pauses = talks[len(before_pauses):]
    # A pause check hears the 0.8 s pause (#4923) and one chunk before it; a tail check 2 s.
    assert all(0.8 <= seconds <= 1.0 or 1.9 <= seconds <= 2.2 for seconds in pauses), pauses
    assert rounds == 3 and "Kolme kertaa." in sent[6], rounds
    # The early pass, then the whole phrase heard again: the words, the 0.8 s pause and
    # every chunk heard while three answers came back (about 2.5 s; the last window
    # checked ends near 2.1 s). The quiet after it sent nothing more.
    assert len(kept[0]) == 2 and kept[0][1] >= 2.3 and kept[1] == 7, kept
    assert timed_out == 1 and "Hidas palvelu." in sent[7], timed_out


@pytest.mark.browser
async def test_the_waiting_microphone_beeps_on_the_streamed_name(tmp_path):
    """Waiting on the detector, each phrase streams to the deck as it is heard
    (#4539): "Hey Jarvis" beeps on the deck's early `woken`, before the phrase ends,
    and the name alone listens with that one beep. A phrase the deck answers `done`
    is not sent as a clip. "Alexa" beeps on the deck's `sure`, before speech recognition
    answers (#4614): a no goes on waiting, its beep standing for no later
    one, and a yes listens with no second beep, words said meanwhile kept.
    One with no `done` 2 s after its end goes as a clip under the same id, and so does
    every phrase while the deck refuses the stream."""
    import asyncio
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    from agentdeck.voice_mode import UNHEARD_LINE

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["voice_idle_seconds"] = 5
    app.state.templates.env.globals["voice_wake"] = "detector"
    wav = _silent_wav()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(_TONES)
        page = await context.new_page()
        await page.clock.install()
        clips, transcribed, marks, frames = [], [], [], []
        # When each of the phrase's audio frames came, to tell its start's burst.
        arrivals, peaks = [], []
        # What the stand-in deck answers each phrase: "woken" early, "done", or
        # nothing; "refuse" closes the stream as a deck with no detector does.
        plan = ["refuse"]
        sockets, refusals, clip_wakes = [], [], []
        # What the stand-in Whisper writes.
        texts = ["Hey Jarvis."]

        async def on_socket(ws):
            sockets.append(ws)
            if plan[-1] == "refuse":
                # Once the page's socket is open (after this handler), as the deck
                # accepts first.
                async def refuse():
                    await asyncio.sleep(0.2)
                    ws.send(json.dumps({"fallback": "no detector"}))
                    await asyncio.sleep(0.2)
                    await ws.close(code=1000)

                refusals.append(asyncio.create_task(refuse()))
                return

            def on_message(message):
                if isinstance(message, bytes):
                    frames.append(len(message))
                    arrivals.append(time.monotonic())
                    # The frame's loudest sample, to tell sound from silence.
                    peaks.append(max(abs(x) for x in struct.unpack(f"<{len(message) // 2}h",
                                                                    message)))
                    current = marks[-1].get("phrase") if marks else None
                    if plan[-1] == "sure" and current and len(frames) == 6:
                        ws.send(json.dumps({"confirming": current}))
                        ws.send(json.dumps({"sure": current, "score": 0.995}))
                    if plan[-1] in ("woken", "sentence") and current and len(frames) == 6:
                        # As the deck says for "Hey Jarvis" (#4788), with where it
                        # crossed (#4804).
                        ws.send(json.dumps({"woken": current, "score": 0.97, "name_only": True,
                                            "at": 0.4}))
                    return
                mark = json.loads(message)
                if "ping" in mark:
                    return
                marks.append(mark)
                if "phrase" in mark:
                    frames.clear()
                    arrivals.clear()
                    peaks.clear()
                if "end" in mark and plan[-1] in ("woken", "sentence", "done"):
                    woke = plan[-1] != "done"
                    done = {"done": mark["end"], "woken": woke, "score": 0.5}
                    if woke:
                        done["name_only"] = True
                    ws.send(json.dumps(done))

            ws.on_message(on_message)

        await page.route_web_socket("**/api/speech/wake-stream*", on_socket)

        async def wake(route):
            clips.append(route.request.url.partition("?id=")[2].partition("&")[0])
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"woken": clips[-1] in clip_wakes,
                                                 "score": 0.01}))

        async def transcribe(route):
            transcribed.append(1)
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"text": texts[-1], "language": "en"}))

        # What is read aloud, with how many phrases were heard by then.
        said = []

        async def say(route):
            said.append((json.loads(route.request.post_data)["text"], len(transcribed)))
            await route.fulfill(status=200, body=wav, content_type="audio/wav")

        # What reaches the chat, past the stand-in fast agent.
        sent = []

        async def inject(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/say", say)
        await page.route("**/api/speech/wake?*", wake)
        await page.route("**/api/speech/wake-log", lambda route: route.fulfill(status=204))
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await _voice_on(page)
        await wait_until(page, "it listens after saying it is on", _LISTENING)
        waiting = f"() => ({_VOICE_STATE})() === 'waiting'"
        await _pick(page, "jarvis")
        await wait_until(page, "it waits for the name", waiting)

        async def speak(ms=900):
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(ms)
            await page.evaluate("__mic.level(0)")

        async def settle(until, step):
            for _ in range(40):
                if until():
                    return
                await page.wait_for_timeout(100)
            raise AssertionError(step)

        # Refused: the phrase goes as a clip, as before the stream.
        await speak()
        await settle(lambda: clips, "a refused stream's phrase is a clip")
        refused = [list(clips), len(sockets)]

        # The stream back, after the 30 s a refusal waits.
        plan.append("done")
        await page.clock.fast_forward(31000)
        await settle(lambda: len(sockets) > 1, "the page connects again")
        await page.wait_for_timeout(300)
        await speak()
        await settle(lambda: any("end" in m for m in marks), "the phrase ends")
        await page.wait_for_timeout(500)
        await page.clock.fast_forward(2500)
        await page.wait_for_timeout(300)
        answered = [len(clips) - 1, marks[0].get("mic") is not None, len(transcribed),
                    await page.evaluate(f"({_VOICE_STATE})()")]

        # No done: a clip 2 s after the end, under the stream's own id.
        plan.append("silent")
        marks.clear()
        # The room heard long enough to fill what goes before a phrase, then a soft
        # "Hey" under the level gate, then the loud name that opens the phrase.
        await page.wait_for_timeout(1000)
        await page.evaluate("__mic.level(0.002)")
        await page.wait_for_timeout(700)
        await speak()
        await settle(lambda: any("end" in m for m in marks), "the silent phrase ends")
        # A waiting phrase starts with 1.3 s of the sound before it (#4824), in one
        # burst as the phrase opens: "Hey" said under the level gate reaches the
        # detector. It was 4 chunks (0.34 s).
        assert arrivals, "the silent phrase streamed no audio"
        burst = sum(1 for at in arrivals if at - arrivals[0] < 0.04)
        # The burst's frames before the loud one that carry the soft sound.
        soft = sum(1 for peak in peaks[: burst - 1] if 20 < peak < 1000)
        await page.wait_for_timeout(300)
        before_two_s = len(clips)
        await page.clock.fast_forward(2100)
        await settle(lambda: len(clips) > before_two_s, "the unanswered phrase is a clip")
        unanswered = [before_two_s - 1, clips[-1] == marks[0]["phrase"]]

        # Sure of the name: the beep while the phrase goes on and nothing has confirmed
        # it. A no goes back to waiting, with no more sound.
        async def sure():
            plan.append("sure")
            marks.clear()
            before = await page.evaluate("__tones.length")
            await page.evaluate("__mic.level(0.5)")
            await wait_until(page, "it beeps on a sure name", f"""() =>
                __tones.length > {before}""", timeout=5000)
            early = not any("end" in m for m in marks)
            await page.evaluate("__mic.level(0)")
            await settle(lambda: any("end" in m for m in marks), "the sure phrase ends")
            return before, early, marks[0]["phrase"]

        before, early, phrase = await sure()
        sockets[-1].send(json.dumps({"done": phrase, "woken": False, "score": 0.995}))
        await page.wait_for_timeout(500)
        taken_back = [early, await page.evaluate(f"__tones.slice({before})"),
                      await page.evaluate(f"({_VOICE_STATE})()"), len(transcribed)]

        # The stream gives up after the early beep: the phrase goes as a clip, and the
        # detector's yes to that listens with no second beep.
        before, early, phrase = await sure()
        clip_wakes.append(phrase)
        connected = len(sockets)
        await sockets[-1].close(code=1000)
        await settle(lambda: phrase in clips, "the phrase is a clip")
        await wait_until(page, "the clip's yes listens", _LISTENING, timeout=8000)
        clipped = [early, await page.evaluate(f"__tones.slice({before})")]
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits after the clip", waiting, timeout=8000)
        await settle(lambda: len(sockets) > connected, "it streams again")
        await page.wait_for_timeout(300)

        # A yes after the phrase ended, with more words said meanwhile: no second beep,
        # and those words are heard as the message.
        before, early, phrase = await sure()
        await speak(600)
        kept = len(transcribed)
        sockets[-1].send(json.dumps({"woken": phrase, "score": 0.95}))
        sockets[-1].send(json.dumps({"done": phrase, "woken": True, "score": 0.995}))
        await settle(lambda: len(transcribed) >= kept + 2, "the name, then the words after it")
        confirmed = [early, (await page.evaluate(f"__tones.slice({before})"))[:1].count(880),
                     await page.evaluate(f"__tones.slice({before}).filter(t => t === 880).length")]
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits again", waiting, timeout=8000)

        # "Hey Jarvis": the beep while the phrase still goes on, then it listens. Its
        # phrase is never heard as words (#4788), which Whisper wrote as "Hate
        # armies!". Its one beep stands for the listening beep: no second (#4902).
        plan.append("woken")
        texts.append("Hate armies!")
        marks.clear()
        kept = len(transcribed)
        tones = await page.evaluate("__tones.length")
        await page.evaluate("__mic.level(0.5)")
        await wait_until(page, "it beeps on the streamed name", f"""() =>
            __tones.length > {tones}""", timeout=5000)
        beeped_early = not any("end" in m for m in marks)
        await page.evaluate("__mic.level(0)")
        await wait_until(page, "the name alone listens", _LISTENING, timeout=5000)
        await page.wait_for_timeout(500)
        jarvis = [await page.evaluate(f"__tones.slice({tones})"),
                  clips[before_two_s + 1:] == clip_wakes, len(transcribed) - kept]

        # "Hey Jarvis" with a sentence after it in the same breath (#4804): the whole
        # phrase is heard as words, and nothing listens for another phrase.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits for the sentence", waiting, timeout=8000)
        plan.append("sentence")
        texts.append("Hey Jarvis, what did the last task do?")
        marks.clear()
        kept = len(transcribed)
        tones = await page.evaluate("__tones.length")
        await speak(3000)
        await settle(lambda: len(transcribed) > kept, "the sentence is heard")
        await page.wait_for_timeout(500)
        sentence = [await page.evaluate(f"__tones.slice({tones})"), len(transcribed) - kept]

        # "Hey Jarvis" said while the chat still works, and the chat's reply lands
        # while the owner goes on talking (#4960): the phrase stays 'waiting' after the
        # beep, and the reply is not read over it. The words go with the line saying it
        # went unheard, so the chat says it again, as for words said while listening.
        await page.clock.fast_forward(31000)
        await wait_until(page, "it waits while the chat works", waiting, timeout=8000)
        await page.evaluate(_TURN + "(['thinking', null])")
        texts.append("Hey Jarvis, and one more thing about the deck chat.")
        marks.clear()
        kept = len(transcribed)
        tones = await page.evaluate("__tones.length")
        await page.evaluate("__mic.level(0.5)")
        await wait_until(page, "it beeps on the name mid-turn", f"""() =>
            __tones.length > {tones}""", timeout=5000)
        await page.evaluate(_TURN + "(['idle', 'The earlier answer.'])")
        await page.wait_for_timeout(2500)
        over_owner = [text for text, _ in said if text == "The earlier answer."]
        await page.evaluate("__mic.level(0)")
        sent_before = len(sent)
        await settle(lambda: len(transcribed) > kept, "the words after the name are heard")
        await settle(lambda: len(sent) > sent_before, "the words are sent")
        await page.wait_for_timeout(2500)
        mid_turn = [[text for text, _ in said if text == "The earlier answer."],
                    sent[sent_before:]]
        await browser.close()

    assert refused[0] and refused[1] == 1
    assert answered == [0, True, 0, "waiting"]
    assert unanswered == [0, True]
    # 1.3 s at the fake microphone's 85 or 93 ms chunks, the loud chunk with it.
    assert burst >= 14, burst
    # The soft "Hey" under the gate reaches the detector: 0.7 s is about 7 chunks,
    # where the old 4-chunk start held at most 3 before the loud one.
    assert soft >= 5, (soft, peaks[:burst])
    assert taken_back == [True, [880], "waiting", 0]
    assert clipped[0] and clipped[1].count(880) == 1
    assert confirmed == [True, 1, 1]
    assert beeped_early
    assert jarvis == [[880], True, 0]
    # The wake beep, then the sent one; then it waits for the name again.
    assert sentence == [[880, 660], 1]
    assert over_owner == []
    assert mid_turn[0] == [], mid_turn
    tail = UNHEARD_LINE.split("}. ")[1]
    assert len(mid_turn[1]) == 1 and tail in mid_turn[1][0], mid_turn


@pytest.mark.browser
async def test_clatter_while_waiting_for_the_name_never_stops_listening(tmp_path):
    """A kitchen waits hours for "Alexa", and every clatter is a listener the detector
    turns away within a second. Those listeners heard sound, so they are no broken
    microphone: however many come, it goes on waiting for the name, and never says
    "Listening stopped" as it did after any four. The page's clock is held still, so
    every listener ends "at once", the quickest a clatter can.
    A microphone that sends nothing at all still stops it: each listener ends after
    3 s with no samples, and after four in a row it rests saying so, rather than
    looping on a dead microphone."""
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["voice_idle_seconds"] = 1
    app.state.templates.env.globals["voice_wake"] = "detector"
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )

        async def new_page():
            # Each page in a context of its own: a page's clock is its context's.
            context = await browser.new_context(
                viewport={"width": 360, "height": 780}, service_workers="block"
            )
            await context.add_init_script(_NO_RECOGNITION)
            await context.add_init_script(_FAKE_MICROPHONE)
            await context.add_init_script(
                """(() => {
                  const Real = window.AudioContext;
                  window.__contexts = [];
                  window.AudioContext = class extends Real {
                    constructor(...a) { super(...a); window.__contexts.push(this); }
                  };
                })();"""
            )
            return await context.new_page()

        page = await new_page()
        woken = []

        async def wake(route):
            woken.append(route.request.url)
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"woken": False, "score": 0.01, "speech_after": False}))

        async def say(route):
            await route.fulfill(status=200, body=_silent_wav(), content_type="audio/wav")

        await page.route("**/api/speech/wake?*", wake)
        await page.route("**/api/speech/say", say)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await _voice_on(page)
        await _pick(page, "jarvis")
        waiting = f"() => ({_VOICE_STATE})() === 'waiting'"
        await wait_until(page, "it waits for the name", waiting, timeout=10000)
        await page.clock.set_fixed_time("2026-11-14T18:00:00")
        for n in range(6):
            await page.evaluate("__mic.pulse(0.5, 150)")
            for _ in range(40):
                if len(woken) > n:
                    break
                await page.wait_for_timeout(100)
            await page.wait_for_timeout(300)
        after = [len(woken), await page.evaluate(f"({_VOICE_STATE})()"),
                 await page.evaluate(_BUBBLE)]

        # A dead microphone, on a page whose clock runs: no samples come, and the
        # browser's resume brings none back.
        dead = await new_page()
        await dead.route("**/api/speech/wake?*", wake)
        await dead.route("**/api/speech/say", say)
        await dead.goto(f"{base_url}/sessions/codex:test:sid")
        await dead.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await _voice_on(dead)
        await _pick(dead, "jarvis")
        await wait_until(dead, "the second page waits for the name", waiting, timeout=10000)
        await dead.evaluate("""() => __contexts.forEach((ctx) => {
            ctx.resume = () => Promise.resolve();
            ctx.suspend();
        })""")
        resting = f"() => ({_VOICE_STATE})() === 'resting'"
        await wait_until(dead, "a dead microphone stops listening", resting, timeout=25000)
        stalled = await dead.evaluate(_BUBBLE)
        await browser.close()

    assert after[0] == 6 and after[1] == "waiting", after
    assert "stopped" not in (after[2] or ""), after
    assert stalled == "Listening stopped · tap 🎤"


@pytest.mark.browser
async def test_voice_mode_reads_with_headphones_and_listens_with_the_mic_its_way(tmp_path):
    """🎧 only reads aloud and 🎤 only listens (#3540). With 🎧 alone a reply is read
    and nothing listens. 🎤 starts in Jarvis (#3787): a tap listens for one message,
    then it waits for "Hey Jarvis", letting talk in the room go and sending the words
    after the name; a tap while it waits listens for one message again, and a tap
    while it listens sends what was heard and goes back to Jarvis. A long press opens
    Jarvis, After replies and Off: After replies turns 🎧 on and waits for
    the name until a reply was read (#5628); Off lets go of the microphone. A fresh page
    starts in Jarvis, and the mode the old menu kept on the device is dropped. With 🎧
    off there is no Jarvis (#4201): once its message is sent 🎤 turns off and lets go of the
    microphone, and the menu has no Jarvis item. A tap while it listens stops at once:
    the bubble says it is sending, and with 🎧 off the microphone is let go of then."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    from agentdeck.voice_mode import VOICE_LINE

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url, scripts=(_TONES,))
        said = host.said
        sent = []

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def sends(count):
            for _ in range(80):
                if len(sent) >= count:
                    return
                await page.wait_for_timeout(50)

        async def reply(text):
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + f"(['idle', '🔊 {text}'])")

        menus = []

        async def pick(mode):
            await _hold(page, mic)
            menus.append(await page.evaluate("""() => { const r = document.querySelector(
                '[data-voice-mic-menu]').getBoundingClientRect();
                return r.left >= 0 && r.right <= innerWidth; }"""))
            await page.locator(f'[data-voice-mic-mode="{mode}"]').click()

        def state_is(state):
            return f"() => ({_VOICE_STATE})() === '{state}'"

        tracks = "() => window.__mic ? __mic.stream.getTracks().map((t) => t.readyState) : []"
        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        mic = page.locator("form.inject-form [data-voice-mic]")
        await button.wait_for(state="visible")
        # A crowded phone composer (an issue chip, Stop) puts 🎤 far left; its menu
        # still opens on the screen (#3540 live check).
        await page.evaluate("""() => document.querySelector('form.inject-form .voice-control')
            .insertAdjacentHTML('afterend', '<span style="flex: none; width: 150px"></span>')""")

        # 🎧 alone: it says it is on, reads a reply, and nothing listens after it.
        await button.click()
        await _until(page, "it said it is on", lambda: said == ["Voice mode on."])
        await reply("Read with the mic off.")
        await _until(page, "the reply was read", lambda: "Read with the mic off." in said)
        await wait_until(page, "nothing listens", state_is("idle"), timeout=6000)
        reads_only = [await page.evaluate(tracks), await page.evaluate(
            "document.querySelector('[data-voice-mic]').hasAttribute('data-voice-hears')")]

        # 🎧 tapped while a reply is read stops only that reading: 🎧 stays on and
        # voice mode with it, and the bubble says what the tap did (#3779).
        host.hold = True
        await reply("A long reply to stop.")
        await wait_until(page, "it reads the long reply", state_is("speaking"), timeout=6000)
        await button.click()
        host.hold = False
        await wait_until(page, "the reading stopped", state_is("idle"))
        hushed = [await button.get_attribute("aria-pressed"),
                  await page.locator(".voice-control .speech-status").text_content(),
                  await page.evaluate("document.documentElement.classList.contains('voice-on')")]

        # 🎤 tapped: it listens for one message at once, which asks for a 🔊 line
        # while 🎧 reads, and then waits for "Hey Jarvis".
        await mic.click()
        await wait_until(page, "🎤 listens", _LISTENING)
        await host.hear("add a test")
        await sends(1)
        await wait_until(page, "it waits for Hey Jarvis", state_is("waiting"), timeout=8000)
        # Talk in the room is let go of while the agent works, and after the reply it
        # waits again; the words after the name are sent.
        await page.evaluate(_TURN + "(['thinking', null])")
        await host.hear("what shall we eat today")
        await page.wait_for_timeout(1500)
        await page.evaluate(_TURN + "(['idle', 'Done.'])")
        await page.wait_for_timeout(1500)
        chatter = [len(sent), await page.evaluate(f"({_VOICE_STATE})()")]
        await host.hear("Hey Jarvis, add a label.")
        await sends(2)
        await wait_until(page, "it waits after the send", state_is("waiting"), timeout=8000)
        # A tap while it waits listens for one message without the name; a tap while
        # it listens sends what was heard at once and goes back to waiting.
        # Tapped while the words are still with the host, they go once back.
        await mic.click()
        await wait_until(page, "a tap listens", _LISTENING)
        host.wait = asyncio.Event()
        await host.hear("run the tests")
        await mic.click()
        host.wait.set()
        host.wait = None
        await sends(3)
        await wait_until(page, "a tap sent it and waits", state_is("waiting"), timeout=8000)
        # Tapped while still talking, the phrase ends there and is sent.
        await mic.click()
        await wait_until(page, "a tap listens again", _LISTENING)
        host.queue.append("and the lint")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        # What the bubble says from the tap on, since the words come back at once.
        bubble = """() => { window.__said = []; new MutationObserver(() => __said.push(
            document.querySelector('.voice-control .speech-status').textContent)).observe(
            document.querySelector('.voice-control .speech-status'),
            { childList: true, characterData: true, subtree: true }); }"""
        await page.evaluate(bubble)
        await mic.click()
        tapped_on = await page.evaluate("__said[0]")
        await page.evaluate("__mic.level(0)")
        await sends(4)
        await wait_until(page, "it waits again", state_is("waiting"), timeout=8000)

        # 🎧 tapped off while After replies listens ends voice mode and lets go of the
        # microphone (#4025).
        await pick("after")
        await wait_until(page, "After replies waits for the name", state_is("waiting"))
        await reply("Heard, then it listens.")
        await wait_until(page, "it listens after the reply", _LISTENING, timeout=6000)
        await button.click()
        await wait_until(page, "🎧 off ended voice mode",
                         "() => !document.documentElement.classList.contains('voice-on')")
        headphones_off = [await button.get_attribute("aria-pressed"), await page.evaluate(tracks),
                          await page.evaluate(
                              "document.querySelector('[data-voice-mic]').hasAttribute('data-voice-hears')")]
        # After replies, from the menu, with 🎧 off: it turns 🎧 on (#5628), and listens
        # once a reply was read.
        await pick("after")
        await wait_until(page, "After replies waits again", state_is("waiting"))
        turned_on = [await button.get_attribute("aria-pressed"), await page.evaluate(tracks)]
        await reply("Read again.")
        await wait_until(page, "it listens after that reply", _LISTENING, timeout=6000)
        await host.hear("and the docs")
        await sends(5)

        # Off, from the menu, then 🎧 off: voice mode ends with the microphone let go of.
        await wait_until(page, "it waits after the send", state_is("waiting"), timeout=8000)
        await pick("off")
        voice_off = "() => !document.documentElement.classList.contains('voice-on')"
        await button.click()
        await wait_until(page, "voice mode ended", voice_off)
        off = await page.evaluate(tracks)

        # A fresh page starts in Jarvis, and the device's old mode is dropped.
        await page.evaluate("localStorage.setItem('agentdeck.voiceListenMode', 'dictate')")
        await page.reload()
        await mic.wait_for(state="visible")
        await mic.click()
        await wait_until(page, "a tap listens through voice mode", _LISTENING)
        fresh = [await page.evaluate("localStorage.getItem('agentdeck.voiceListenMode')"),
                 await mic.get_attribute("aria-pressed")]
        # 🎧 off (#4201): once the message is sent 🎤 turns off, waiting for no name.
        await host.hear("check the build")
        await sends(6)
        await wait_until(page, "🎤 alone turned off after the send", voice_off, timeout=8000)
        plain = [await page.evaluate(tracks), await mic.get_attribute("title")]
        # Tapped while still talking with 🎧 off: it says it sends, the microphone is
        # let go of at the tap, and the words go once.
        await mic.click()
        await wait_until(page, "a tap listens with 🎧 off", _LISTENING)
        host.queue.append("and the release notes")
        await page.evaluate("__mic.level(0.5)")
        await page.wait_for_timeout(500)
        await page.evaluate(bubble)
        host.wait = asyncio.Event()
        await mic.click()
        tapped_off = [await page.evaluate("__said[0]"), await page.evaluate(tracks),
                      await mic.get_attribute("data-voice-hears"),
                      await mic.get_attribute("data-voice-state")]
        await page.evaluate("__mic.level(0)")
        # Tapped again while those words are still with the host (#4201 review): they
        # still go, once, and 🎤 then listens for the next message.
        await page.wait_for_timeout(300)
        await page.evaluate("window.__tones.length = 0")
        await mic.click()
        retapped = await mic.get_attribute("data-voice-hears")
        # Its high beep waits for the listening itself (#5628).
        await page.wait_for_timeout(300)
        early_tones = await page.evaluate("window.__tones.splice(0)")
        host.wait.set()
        host.wait = None
        await sends(7)
        await wait_until(page, "a tap listens once more", _LISTENING, timeout=8000)
        await wait_until(page, "it beeps as it listens", "() => window.__tones.includes(880)")
        await _hold(page, mic)
        ticked = await page.evaluate("""() => [...document.querySelectorAll(
            '[data-voice-mic-mode]')].filter((b) => !b.hidden).map((b) => b.dataset.voiceMicMode
            + ':' + b.getAttribute('aria-checked'))""")
        # Tapped with nothing said, with 🎧 off: it stops at once, nothing transcribed.
        await page.mouse.click(380, 100)
        phrases = len(host.phrases)
        await mic.click()
        empty_tap = [await page.evaluate(voice_off), await page.evaluate(tracks)]
        # No words for the idle spell, with 🎧 off: 🎤 turns off rather than waiting
        # for "Hey Jarvis" (#4201).
        await page.evaluate("""() => document.querySelector('[data-voice-button]')
            .closest('.voice-control').setAttribute('data-voice-idle-seconds', '1')""")
        await mic.click()
        await wait_until(page, "a tap listens before the idle spell", _LISTENING)
        await wait_until(page, "🎤 turned off after the idle spell", voice_off, timeout=6000)
        idled = [await page.evaluate(tracks), len(host.phrases) - phrases]
        # After replies picked while 🎤 alone listens ends that listening: one low beep.
        await mic.click()
        await wait_until(page, "a tap listens before the pick", _LISTENING)
        await page.evaluate("""() => { window.__tones.length = 0; document.querySelector(
            '[data-voice-mic-mode="after"]').click(); }""")
        await wait_until(page, "After replies waits after the pick", state_is("waiting"),
                         timeout=8000)
        picked_tones = await page.evaluate("window.__tones.filter((f) => f === 330)")
        await browser.close()

    def has(body, words):
        return words in body or words.replace(" ", "+") in body

    assert reads_only == [[], False]
    assert hushed == ["true", "Stopped reading", True]
    assert menus == [True, True, True]
    assert VOICE_LINE.split(" ")[0] in sent[0] and has(sent[0], "add a test")
    assert chatter == [1, "waiting"]
    assert has(sent[1], "add a label") and "Jarvis" not in sent[1]
    assert has(sent[2], "run the tests")
    assert has(sent[3], "and the lint")
    assert tapped_on == "Sending…"
    assert headphones_off == ["false", ["ended"], False]
    assert turned_on == ["true", ["live"]]
    assert VOICE_LINE.split(" ")[0] in sent[4] and has(sent[4], "and the docs")
    assert off == ["ended"]
    assert fresh == [None, "false"]
    assert has(sent[5], "check the build")
    assert plain == [["ended"], "Tap to talk · hold for After replies or Off"]
    assert tapped_off == ["Sending…", ["ended"], None, None]
    assert has(sent[6], "and the release notes") and len(sent) == 7
    assert retapped is not None and 880 not in early_tones
    assert ticked == ["after:false", "off:false"]
    assert empty_tap == [True, ["ended"]]
    assert idled == [["ended"], 0] and picked_tones == [330]


@pytest.mark.browser
async def test_voice_mode_reads_a_reply_a_sentence_at_a_time(tmp_path):
    """A reply is asked for a sentence at a time: the first plays before the next is
    made, and the next plays once it is (#3480)."""
    import asyncio
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["speech_language"] = "auto"
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script("""
            window.__starts = 0;
            const start = AudioBufferSourceNode.prototype.start;
            AudioBufferSourceNode.prototype.start = function () {
              __starts += 1;
              return start.apply(this, arguments);
            };
        """)
        page = await context.new_page()
        said, made = [], asyncio.Event()

        async def say(route):
            text = json.loads(route.request.post_data)["text"]
            said.append(text)
            if text == "Made later.":
                await made.wait()
            await route.fulfill(status=200, body=_silent_wav(), content_type="audio/wav")

        await page.route("**/api/speech/say", say)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        await button.wait_for(state="visible")
        await _voice_on(page)
        state = ("() => document.querySelector('[data-voice-button]')"
                 ".getAttribute('data-voice-state')")
        listening = f"() => ({state})() === 'listening'"
        await wait_until(page, "it listens after saying it is on", listening)

        # The first sentence plays while the next is still being made; the next
        # plays once it arrives, and then it listens.
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate("__starts = 0")
        await page.evaluate(_TURN + "(['idle', '🔊 First one. Made later.'])")
        for _ in range(40):
            if "Made later." in said:
                break
            await page.wait_for_timeout(100)
        await page.wait_for_timeout(500)
        split = [said[-2:], await page.evaluate("__starts"), await page.evaluate(f"({state})()")]
        made.set()
        await wait_until(page, "it listens after both sentences", listening)
        both = await page.evaluate("__starts")
        await browser.close()

    assert split == [["First one.", "Made later."], 1, "speaking"] and both == 2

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

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        sent, phrases, queries = [], [], []
        heard = ["Fix the login bug.", "and add a test"]
        host = {"up": True}

        async def inject(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(status=202, body="", content_type="text/html")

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

        draft = "() => document.querySelector('form.inject-form textarea').value"
        bubble = "form.inject-form .speech-control:not(.voice-control) .speech-status"
        context = await browser.new_context(service_workers="block")
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.route(_VOICE_MODE_JS, lambda route: route.abort())
        page = await context.new_page()
        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-speech-button]")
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
        async with page.expect_response("**/inject"):
            await page.locator("form.inject-form textarea").press("Enter")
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
        await context.route(_VOICE_MODE_JS, lambda route: route.abort())
        page = await context.new_page()
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-speech-button]").click()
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


def _tone(body, hz):
    """How loud the `hz` tone is in a 16 kHz WAV, as a sine's amplitude (Goertzel)."""
    import io
    import math
    import wave

    with wave.open(io.BytesIO(body)) as clip:
        rate = clip.getframerate()
        frames = clip.readframes(clip.getnframes())
    samples = [v / 32767 for v in memoryview(frames).cast("h")]
    coeff = 2 * math.cos(2 * math.pi * hz / rate)
    s1 = s2 = 0.0
    for sample in samples:
        s1, s2 = sample + coeff * s1 - s2, s1
    return 2 * math.sqrt(max(0.0, s1 * s1 + s2 * s2 - coeff * s1 * s2)) / max(1, len(samples))


@pytest.mark.browser
async def test_voice_mode_ends_a_phrase_in_road_rumble(tmp_path):
    """On a phone's own microphone in a car, rumble under 150 Hz rising and falling
    louder than the voice held every phrase open to its 28 s cap (#4249). Measured
    above 150 Hz, the rumble keeps no phrase open: the words go to the host within
    a few seconds of the owner stopping, outside Jarvis and to the wake word
    detector in Jarvis mode alike, and what is sent holds the words. Each phrase
    names the microphone that heard it, as heard."""
    import json
    import time

    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["voice_wake"] = "detector"
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        woken = []

        async def wake(route):
            woken.append((time.monotonic(), route.request.post_data_buffer))
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"woken": False, "score": 0.01}))

        await page.route("**/api/speech/wake?id=*", wake)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await _voice_on(page)
        await wait_until(page, "it listens", _LISTENING)
        await page.evaluate("__mic.rumble(0.3, 0.5, 40000)")
        # Long enough for the room's line to settle on the rumble; a phrase its first
        # rise starts ends meanwhile.
        await page.wait_for_timeout(3000)
        before = len(host.phrases)
        await host.sound(600)
        stopped = time.monotonic()
        for _ in range(100):
            if len(host.phrases) > before:
                break
            await page.wait_for_timeout(50)
        took = time.monotonic() - stopped
        said = host.bodies[-1]
        # Waiting for "Hey Jarvis", the phrase goes to the detector as soon.
        await _pick(page, "jarvis")
        await wait_until(page, "it waits for the wake word",
                         f"() => ({_VOICE_STATE})() === 'waiting'")
        await page.wait_for_timeout(1500)
        before = len(woken)
        await host.sound(600)
        stopped = time.monotonic()
        for _ in range(100):
            if len(woken) > before:
                break
            await page.wait_for_timeout(50)
        to_detector = (woken[-1][0] if len(woken) > before else time.monotonic()) - stopped
        # The microphone a phrase names is the one that heard each chunk, fixed as it
        # is heard: a headset the browser cannot open gives the default microphone,
        # said so, and a switch mid-phrase names both in turn (#4249 review).
        mics = await page.evaluate("""async () => {
          const S = AgentDeckDictation, media = navigator.mediaDevices;
          const open = media.getUserMedia, mic = window.__mic;
          media.getUserMedia = (c) => c.audio.deviceId && c.audio.deviceId.exact === 'gone'
            ? Promise.reject(new DOMException('gone', 'OverconstrainedError')) : open(c);
          const headset = { echoCancellation: true, noiseSuppression: true, autoGainControl: true };
          const missed = await S.openMic({ ...headset, deviceId: { exact: 'gone' } });
          const got = await S.openMic({ ...headset, deviceId: { exact: 'pods' } });
          media.getUserMedia = open;
          window.__mic = mic;
          const ctx = new AudioContext();
          const cap = new S.Capture(ctx, got);
          const heard = [];
          const wait = (n) => new Promise((done) => {
            const look = () => heard.length >= n ? done() : setTimeout(look, 20);
            look();
          });
          cap.sink = (samples) => heard.push(samples);
          await wait(2);
          cap.release();
          cap.attach(missed);
          await wait(heard.length + 3);
          const name = S.wav(heard, ctx.sampleRate).mic;
          cap.close();
          return [missed.missed, missed.device, got.device, name];
        }""")
        await browser.close()

    assert took < 3, f"the phrase ended {took:.1f} s after the words"
    assert to_detector < 3, f"the detector heard it {to_detector:.1f} s after the words"
    # What was sent holds the "words" (a 440 Hz tone at 0.5 for 0.6 s), not rumble alone:
    # averaged over a clip of up to 4 s, at least a quarter second of it.
    assert _tone(said, 440) > 0.03
    assert _tone(woken[-1][1], 440) > 0.03
    node = "MediaStreamAudioDestinationNode · call"
    assert mics == [True, "", "pods", f"{node} → {node} · not the headset asked for"]


@pytest.mark.browser
async def test_voice_mode_never_uses_the_browsers_own_speech(tmp_path):
    """Voice mode listens and speaks only through the deck's speech service (#3470),
    in a browser with speech of its own too (Chrome). With no service there is no 🎧.
    A service that cannot speak, or cannot hear once its retries run out, turns voice
    mode off and says why, with the low beep when it was listening (#5628); the browser's
    voice and recognizer are never touched."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    globals_ = app.state.templates.env.globals
    wav = _silent_wav()
    got = {}
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        current = {}
        for case in ("no service", "cannot speak", "cannot hear"):
            current["case"] = case
            globals_["host_speech"] = case != "no service"
            context = await browser.new_context(
                viewport={"width": 360, "height": 780}, service_workers="block"
            )
            await context.add_init_script(_FAKE_RECOGNITION)
            await context.add_init_script(_FAKE_SYNTHESIS)
            await context.add_init_script(_FAKE_MICROPHONE)
            await context.add_init_script(_TONES)
            page = await context.new_page()

            async def say(route):
                if current["case"] == "cannot speak":
                    await route.fulfill(status=503, body="{}", content_type="application/json")
                else:
                    await route.fulfill(status=200, body=wav, content_type="audio/wav")

            async def transcribe(route):
                await route.fulfill(status=503, body="{}", content_type="application/json")

            await page.route("**/api/speech/say", say)
            await page.route("**/api/speech/transcribe*", transcribe)
            await page.goto(f"{base_url}/sessions/codex:test:sid")
            button = page.locator("form.inject-form [data-voice-button]")
            if case == "no service":
                await page.locator("form.inject-form [data-speech-button]").wait_for()
                got[case] = await button.count()
                await context.close()
                continue
            await _voice_on(page)
            if case == "cannot hear":
                await wait_until(page, "it listens", _LISTENING)
                await page.evaluate("__mic.level(0.5)")
                await page.wait_for_timeout(400)
                await page.evaluate("__mic.level(0)")
            await wait_until(page, "voice mode turned off", """() => document.querySelector(
                '[data-voice-button]').getAttribute('aria-pressed') === 'false'""", timeout=15000)
            got[case] = await page.evaluate(
                """() => [document.querySelector('.voice-control .speech-status').textContent,
                          __voice.spoken.length, __speech.made.length,
                          __tones.filter((f) => [880, 330].includes(f))]""")
            await context.close()
        await browser.close()

    assert got == {
        "no service": 0,
        "cannot speak": ["Speech service unreachable", 0, 0, []],
        "cannot hear": ["Speech service unreachable", 0, 0, [880, 330]],
    }


@pytest.mark.browser
async def test_the_deck_chat_loads_and_listens_with_the_browsers_own_speech_api(tmp_path):
    """No fakes: Chromium's own speech objects. Asking for on-device recognition
    (`SpeechRecognition.available()`, `processLocally`) crashed every page in Chromium
    149 (#3403 live check), and every test above replaces the API, so none saw it.
    Only 🎤 uses them since #3470: voice mode needs the deck's speech service."""
    from conftest import async_playwright
    from test_inject import _live_server, _web_app

    from agentdeck import meta_chat

    app = _web_app(tmp_path)
    app.state.db.record_deck_chat_start("first", meta_chat.FIRST)
    app.state.app_state.budget_db.record_session_token("first", "codex:test:sid")
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(service_workers="block")
        page = await context.new_page()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.wait_for_timeout(500)
        await page.locator("form.inject-form [data-speech-button]").click(timeout=5000)
        await page.wait_for_timeout(500)
        alive = await page.evaluate("1 + 1")
        await browser.close()

    assert alive == 2


# Every audio context the page makes, as `__contexts`; with `holdSound` in the tab's
# storage, one that never starts, as a page with no tap may get.
_HELD_SOUND = """
(() => {
  const Real = window.AudioContext;
  const hold = sessionStorage.getItem('holdSound') === '1';
  sessionStorage.removeItem('holdSound');
  window.__contexts = [];
  window.AudioContext = class extends Real {
    constructor(...a) { super(...a); window.__contexts.push(this); if (hold) this.suspend(); }
    get state() { return hold ? 'suspended' : super.state; }
    resume() { return hold ? new Promise(() => {}) : super.resume(); }
  };
})();
"""


# How many 30 Hz tones the page plays and has not stopped: the inaudible one that keeps
# the app's hidden page from being frozen (#4958). Beeps and the fake microphone's own
# tones are other pitches.
_AWAKE_TONES = """
(() => {
  window.__tones = 0;
  const make = AudioContext.prototype.createOscillator;
  AudioContext.prototype.createOscillator = function () {
    const tone = make.call(this);
    const start = tone.start.bind(tone);
    const stop = tone.stop.bind(tone);
    tone.start = (...a) => {
      tone.keeps = tone.frequency.value === 30;
      if (tone.keeps) { window.__tones += 1; window.__toneContext = tone.context; }
      return start(...a);
    };
    tone.stop = (...a) => {
      if (tone.keeps) window.__tones -= 1;
      tone.keeps = false;
      return stop(...a);
    };
    return tone;
  };
})();
"""


@pytest.mark.browser
async def test_voice_mode_in_the_android_app_goes_on_in_the_background_only_with_headphones(
    tmp_path,
):
    """Inside the Android app (#4860) the app answers whether voice may go on: in front,
    or headphones connected. The page says it listens and acknowledges each answer on
    its console. A `false` pauses voice mode with the microphone closed and keeps a
    reply that arrives unread; a later `true` resumes it by itself, reading the reply it
    missed and listening again, as often as headphones come and go. With headphones,
    the page stopped in the background, or the browser not listening or reading
    hidden, starts again by itself (#4904), ever more slowly while it keeps being
    refused, never waiting for a tap; a freeze meanwhile keeps that wait. After a
    reload, carrying voice mode on waits for the first answer; a `false` one keeps it
    paused without opening the microphone, and a page whose sound will not start
    waits for a tap whatever the app says. Hidden with headphones it plays an
    inaudible tone, so the WebView never freezes it (#4958); shown, or without
    headphones, it plays none.
    Outside the app the gate is open (every other voice test)."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    def answer(allowed, seq):
        flag = "true" if allowed else "false"
        return ("document.dispatchEvent(new CustomEvent('agentdeck-app-background-voice',"
                f"{{detail: {{allowed: {flag}, seq: {seq}}}}}))")

    live = "() => __streams.filter((s) => s.active).length"
    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(
            playwright, base_url, phone=False, scripts=(_VISIBILITY, _HELD_SOUND, _AWAKE_TONES),
            agent_suffix=" AgentDeckApp/514241")
        logs = []
        page.on("console", lambda message: logs.append(message.text))
        try:
            await page.goto(f"{base_url}/sessions/codex:test:sid")
            await _until(page, "the page says it listens",
                         lambda: "agentdeck-app-voice-ready" in logs)
            await page.evaluate(answer(True, 1))
            await _until(page, "answer 1 acknowledged", lambda: "agentdeck-app-ack:1" in logs)
            await _voice_on(page)
            await wait_until(page, "voice mode listens", _LISTENING)
            assert await page.evaluate(live) == 1

            # No headphones with the app in the background: paused, microphone closed.
            await page.evaluate(_HIDE + "(true)")
            await page.evaluate(answer(False, 2))
            await _until(page, "answer 2 acknowledged", lambda: "agentdeck-app-ack:2" in logs)
            await wait_until(page, "it pauses for headphones", f"""() => ({_BUBBLE}) ===
                'Paused · no headphones in background'""")
            assert await page.evaluate(live) == 0
            assert await page.evaluate("() => __tones") == 0

            # A reply arriving is not read; headphones coming back resume voice mode by
            # themselves, still in the background: the missed reply, then listening.
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + "(['idle', '🔊 Missed reply.'])")
            await page.wait_for_timeout(500)
            assert "Missed reply." not in host.said
            assert await page.evaluate(_VOICE_STATE) == "resting"
            assert await page.evaluate(live) == 0
            await page.evaluate(answer(True, 3))
            await _until(page, "the missed reply is read", lambda: "Missed reply." in host.said)
            await wait_until(page, "it listens again", _LISTENING)
            assert await page.evaluate(live) == 1
            # Hidden with headphones: the inaudible tone keeps the page from freezing.
            assert await page.evaluate("() => __tones") == 1

            # And again: a second time headphones go and come back.
            await page.evaluate(answer(False, 4))
            await wait_until(page, "it pauses again", f"""() => ({_BUBBLE}) ===
                'Paused · no headphones in background'""")
            assert await page.evaluate(live) == 0
            assert await page.evaluate("() => __tones") == 0
            await page.evaluate(answer(True, 5))
            await wait_until(page, "it listens after the second return", _LISTENING)
            assert await page.evaluate(live) == 1

            # Answers that sat on the page while paused (#5232): each one's reading is
            # refused before any sound, so they did not land during a reading, and only
            # the newest is read when headphones come back.
            said_before = len(host.said)
            await page.evaluate(answer(False, 50))
            await wait_until(page, "it pauses for the backlog", f"""() => ({_BUBBLE}) ===
                'Paused · no headphones in background'""")
            for reply in ("Paused one.", "Paused two."):
                await page.evaluate(_ROW + "('user:')")
                await page.evaluate(_TURN + "(['thinking', null])")
                await page.evaluate(_TURN + f"(['idle', '🔊 {reply}'])")
                await page.wait_for_timeout(300)
            await page.evaluate(answer(True, 51))
            await _until(page, "the newest paused answer is read",
                         lambda: "Paused two." in host.said[said_before:])
            await wait_until(page, "it listens after the backlog", _LISTENING)
            paused_backlog = host.said[said_before:]

            # A reading paused midway: what landed while it was heard follows it in
            # turn; what landed during the pause gives way to the newest (#5232).
            said_before = len(host.said)
            host.held = {"Mixed A."}
            await page.evaluate(_ROW + "('user:')")
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + "(['idle', '🔊 Mixed A.'])")
            await _until(page, "A is being read", lambda: "Mixed A." in host.said[said_before:])
            await page.evaluate(_ROW + "('user:')")
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + "(['idle', '🔊 Mixed B.'])")
            await page.evaluate(answer(False, 52))
            await wait_until(page, "it pauses mid-reading", f"""() => ({_BUBBLE}) ===
                'Paused · no headphones in background'""")
            for reply in ("Mixed C.", "Mixed D."):
                await page.evaluate(_ROW + "('user:')")
                await page.evaluate(_TURN + "(['thinking', null])")
                await page.evaluate(_TURN + f"(['idle', '🔊 {reply}'])")
                await page.wait_for_timeout(300)
            # Resumed, A is read again; E and F land while it is heard (#5235 review): D,
            # newest when that sound began, is no answer landing after it, and E is not
            # skipped for the newest because C and D before it are not taken in turn.
            host.held = set()
            host.hold = 3
            await page.evaluate(answer(True, 53))
            await _until(page, "A is read again",
                         lambda: host.said[said_before:].count("Mixed A.") == 2)
            for reply in ("Mixed E.", "Mixed F."):
                await page.evaluate(_ROW + "('user:')")
                await page.evaluate(_TURN + "(['thinking', null])")
                await page.evaluate(_TURN + f"(['idle', '🔊 {reply}'])")
            host.hold = False
            await _until(page, "the newest mixed answer is read",
                         lambda: "Mixed F." in host.said[said_before:], timeout_ms=15000)
            await wait_until(page, "it listens after the mixed backlog", _LISTENING)
            mixed_backlog = host.said[said_before:]

            # With headphones, the WebView stopping the page in the background is no
            # pause (#4904): woken, it listens again by itself.
            logs.clear()
            await page.evaluate("""() => { document.dispatchEvent(new Event('freeze'));
                document.dispatchEvent(new Event('resume')); }""")
            await _until(page, "the stop is logged for the app",
                         lambda: "agentdeck-voice-frozen" in logs)
            await wait_until(page, "it listens again after the stop", _LISTENING)
            assert await page.evaluate(_BUBBLE) != "Paused · tab stopped in background"

            # A reply the browser will not start reading in the background: read again
            # by itself once it will, then listening (#4904).
            host.hang = True
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + "(['idle', '🔊 Hung reply.'])")
            await wait_until(page, "the reading starts again by itself", f"""() => ({_BUBBLE})
                === 'Background stopped voice · starting again'""", timeout=10000)
            host.hang = False
            await _until(page, "the hung reply is read again",
                         lambda: host.said.count("Hung reply.") >= 2)
            await wait_until(page, "it listens after the reading", _LISTENING)
            assert any(line.startswith("agentdeck-voice-retry:speak:") for line in logs)

            # The browser stopping its sound hidden: voice mode starts again by itself,
            # its sound with it, and the tone plays on a running context (#4958).
            await page.evaluate("() => __contexts.forEach((ctx) => ctx.suspend())")
            await wait_until(page, "it starts again by itself", f"""() => ({_BUBBLE}) ===
                'Background stopped voice · starting again'""", timeout=8000)
            # (Its wait has grown with the stops before, none followed by a listener
            # that ran its time.)
            await wait_until(page, "its sound back, it listens", _LISTENING, timeout=20000)
            assert await page.evaluate("() => __tones") == 1
            assert await page.evaluate("() => __toneContext.state") == "running"

            # A browser that will not give the sound back: asked again ever more slowly,
            # never left paused for a tap. A freeze while it waits keeps that wait.
            retrying = f"""() => ({_BUBBLE}) === 'Background stopped voice · starting again'"""
            await page.evaluate("""() => __contexts.forEach((ctx) => {
                ctx.resume = () => Promise.resolve(); ctx.suspend(); })""")
            await _until(page, "a third stop in a row starts again too",
                         lambda: any(line.startswith("agentdeck-voice-retry:listen:3")
                                     for line in logs), timeout_ms=30000)
            await wait_until(page, "it waits to start again", retrying)
            await page.evaluate("""() => { document.dispatchEvent(new Event('freeze'));
                document.dispatchEvent(new Event('resume')); }""")
            assert await page.evaluate(retrying)
            # The app repeating its `true` (any audio-device change) does not cut the
            # growing wait short: only headphones coming back after a `false` do.
            await page.evaluate(answer(True, 100))
            await _until(page, "the repeat acknowledged", lambda: "agentdeck-app-ack:100" in logs)
            await page.wait_for_timeout(300)
            assert await page.evaluate(retrying)
            assert await page.evaluate(_VOICE_STATE) == "resting"
            # Headphones out close the microphone; back, they start it again themselves.
            await page.evaluate(answer(False, 6))
            await _until(page, "answer 6 acknowledged", lambda: "agentdeck-app-ack:6" in logs)
            await wait_until(page, "it waits for headphones", f"""() => ({_BUBBLE}) ===
                'Paused · no headphones in background'""")
            assert await page.evaluate(live) == 0
            await page.evaluate(
                "() => __contexts.forEach((ctx) => { delete ctx.resume; ctx.resume(); })")
            await page.evaluate(answer(True, 7))
            await wait_until(page, "headphones back, it listens again", _LISTENING)
            assert await page.evaluate(live) == 1
            assert await page.evaluate("() => __tones") == 1
            await page.evaluate(_HIDE + "(false)")
            assert await page.evaluate("() => __tones") == 0

            # A reload answered `false` stays paused and never opens the microphone.
            logs.clear()
            await page.reload()
            await _until(page, "the reloaded page says it listens",
                         lambda: "agentdeck-app-voice-ready" in logs)
            await page.evaluate(answer(False, 8))
            await _until(page, "answer 8 acknowledged", lambda: "agentdeck-app-ack:8" in logs)
            await page.wait_for_timeout(1000)
            assert await page.evaluate("() => __streams.length") == 0
            assert await page.evaluate(_VOICE_STATE) == "resting"
            # Headphones back carry it on.
            await page.evaluate(answer(True, 9))
            await wait_until(page, "the reload carries on with headphones", _LISTENING)

            # A reload carries voice mode on only once the app has answered.
            logs.clear()
            await page.reload()
            await _until(page, "the reloaded page says it listens",
                         lambda: "agentdeck-app-voice-ready" in logs)
            await page.wait_for_timeout(1000)
            held = await page.evaluate(_VOICE_STATE)
            await page.evaluate(answer(True, 10))
            await wait_until(page, "it carries on after the answer", _LISTENING)

            # A reload whose sound will not start waits for a tap, headphones or not.
            logs.clear()
            await page.evaluate("() => sessionStorage.setItem('holdSound', '1')")
            await page.reload()
            await _until(page, "the soundless page says it listens",
                         lambda: "agentdeck-app-voice-ready" in logs)
            await page.evaluate(answer(False, 11))
            await wait_until(page, "it waits for a tap", f"""() => ({_BUBBLE}) ===
                'Voice mode paused · tap 🎧 to go on'""")
            await page.evaluate(answer(True, 12))
            await _until(page, "answer 12 acknowledged", lambda: "agentdeck-app-ack:12" in logs)
            await page.wait_for_timeout(1000)
            assert await page.evaluate(_BUBBLE) == "Voice mode paused · tap 🎧 to go on"
            assert await page.evaluate("() => __streams.length") == 0
            # A freeze of a page resting on purpose with headphones leaves that rest as
            # it was, not a "tab stopped" pause (#4904).
            await page.evaluate("""() => { document.dispatchEvent(new Event('freeze'));
                document.dispatchEvent(new Event('resume')); }""")
            await page.wait_for_timeout(300)
            assert await page.evaluate(_BUBBLE) == "Voice mode paused · tap 🎧 to go on"
        finally:
            await browser.close()
    assert held not in ("listening", "speaking")
    assert paused_backlog == ["Paused two."], paused_backlog
    assert mixed_backlog == ["Mixed A.", "Mixed A.", "Mixed B.", "Mixed E.", "Mixed F."], (
        mixed_backlog)


@pytest.mark.browser
async def test_an_airpods_press_in_the_app_listens_once_in_every_state(tmp_path):
    """An AirPods press in the Android app (#5003): whenever voice mode is on, the page
    wants presses, and a press (`agentdeck-app-press`) listens for one message, in
    place of "Hey Jarvis". While 🎤 waits for the name it listens at once; while a reply
    is read it stops it and listens; with 🎤 off it opens the microphone for that one
    message and closes it after (sent, silence, a second press, a dead microphone).
    While it listens, a press ends the message and keeps 🎤's mode: After replies
    stays. Once used, voice mode rests for the next press with 🎧 off too, until Off.
    Each press and the app's own press records go to the voice log, and "Send press
    log" asks the app for them."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    def press(n, call=False):
        return ("document.dispatchEvent(new CustomEvent('agentdeck-app-press',"
                f"{{detail: {{n: {n}, call: {str(call).lower()},"
                f" log: [{{n: {n}, at: Date.now(), what: 'key received',"
                " audio: 'in communication', route: 'AirPods Pro (8)'}]}}))")

    allowed = ("document.dispatchEvent(new CustomEvent('agentdeck-app-background-voice',"
               "{detail: {allowed: true, seq: 1}}))")
    live = "() => __streams.filter((s) => s.active).length"
    idle = f"() => ({_VOICE_STATE})() === 'idle'"
    hears = ("() => document.querySelector('form.inject-form [data-voice-mic]')"
             ".hasAttribute('data-voice-hears')")
    app = _host_voice_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["voice_idle_seconds"] = 1
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(
            playwright, base_url, phone=False, agent_suffix=" AgentDeckApp/514241",
            scripts=("""(() => {
              const Real = window.AudioContext;
              window.__contexts = [];
              window.AudioContext = class extends Real {
                constructor(...a) { super(...a); window.__contexts.push(this); }
              };
            })();""",))
        logs, sent, rows, keyed = [], [], [], []
        page.on("console", lambda message: logs.append(message.text))
        asked = []
        page.on("console", lambda message: message.text == "agentdeck-app-press-log"
                and asked.append(1))

        async def fulfil(route):
            sent.append(route.request.post_data or "")
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def voice_sent(route):
            body = json.loads(route.request.post_data or "{}")
            rows.extend(body.get("press") or [])
            keyed.extend((body.get("session_key"), r.get("what")) for r in body.get("press") or [])
            await route.fulfill(status=204)

        await page.route("**/sessions/codex:test:sid/inject", fulfil)
        await page.route("**/api/voice/sent", voice_sent)

        async def says(text):
            before = len(sent)
            await host.hear(text)
            await _until(page, f"{text!r} is sent", lambda: len(sent) > before)
            return sent[-1]

        try:
            await page.goto(f"{base_url}/sessions/codex:test:sid")
            await _until(page, "the page says it listens",
                         lambda: "agentdeck-app-voice-ready" in logs)
            await page.evaluate(allowed)
            # 🎧 on: voice mode on and presses wanted. The app's records come with
            # each press; nothing is collected on its own (#5122, the owner's choice).
            await page.locator("form.inject-form [data-voice-button]").click()
            await _until(page, "the app is asked for presses",
                         lambda: "agentdeck-app-presses:1" in logs)
            await _pick(page, "jarvis")
            await wait_until(page, "it waits for the name",
                             f"() => ({_VOICE_STATE})() === 'waiting'")

            # Waiting for "Hey Jarvis": a press listens at once, and Jarvis stays.
            await page.evaluate(press(1, call=True))
            await wait_until(page, "a press listens with no name", _LISTENING)
            assert "fix" in await says("fix the login bug")
            await wait_until(page, "back to waiting for the name",
                             f"() => ({_VOICE_STATE})() === 'waiting'", timeout=10000)
            assert await page.evaluate(hears)

            # A reply being read: the press stops it and listens.
            host.hold = True
            await page.evaluate(_TURN + "(['thinking', null])")
            await page.evaluate(_TURN + "(['idle', '🔊 Read this out.'])")
            await wait_until(page, "it reads the reply",
                             f"() => ({_VOICE_STATE})() === 'speaking'", timeout=6000)
            await page.evaluate(press(2))
            host.hold = False
            await wait_until(page, "a press over the reading listens", _LISTENING)
            assert "deploy" in await says("deploy it")

            # After replies: a press while it listens ends the message, and the mode stays.
            await _listen_on(page)
            await wait_until(page, "it listens", _LISTENING)
            await page.evaluate(press(3))
            await wait_until(page, "it listens again after the press", _LISTENING)
            await page.wait_for_timeout(300)
            always = [await page.evaluate(hears), await page.evaluate(f"({_VOICE_STATE})()")]

            # There, a phrase cut by a press while it is still being said: its words go
            # once, and a press while they are with the host is ignored, the mode kept.
            host.queue.append("and the release notes")
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(500)
            host.wait = asyncio.Event()
            before = len(sent)
            await page.evaluate(press(31, call=True))
            await page.evaluate("__mic.level(0)")
            await _until(page, "the cut press is logged",
                         lambda: any(r.get("n") == 31 and r.get("source") == "page"
                                     for r in rows))
            await page.evaluate(press(32))
            await _until(page, "the pending press is logged",
                         lambda: any(r.get("n") == 32 and r.get("source") == "page"
                                     for r in rows))
            pending = [len(sent) - before, await page.evaluate(hears)]
            host.wait.set()
            host.wait = None
            await _until(page, "the cut phrase is sent", lambda: len(sent) > before)
            await wait_until(page, "it listens after the send", _LISTENING, timeout=8000)
            await page.wait_for_timeout(500)
            cut_sends = [len(sent) - before, "release notes" in sent[-1],
                         await page.evaluate(hears)]

            # 🎤 off: it rests with the microphone closed, and a press opens it for one
            # message, which closes it again.
            await _pick(page, "off")
            await wait_until(page, "it rests with 🎤 off", idle)
            await wait_until(page, "no stream with 🎤 off", f"() => ({live})() === 0")
            # A call-link drop with the deck's microphone closed is another call's:
            # it opens nothing (#5003 review).
            await page.evaluate(press(41, call=True))
            assert await page.evaluate(live) == 0
            assert await page.evaluate(idle)
            await page.evaluate(press(4))
            await wait_until(page, "a press listens for a message", _LISTENING)
            assert "login" in await says("fix the login bug")
            await wait_until(page, "no stream after the send", f"() => ({live})() === 0")
            await wait_until(page, "it rests after the send", idle, timeout=10000)
            assert not await page.evaluate(hears)

            # Silence gives up and closes the microphone again.
            await page.evaluate(press(5))
            await wait_until(page, "a press listens", _LISTENING)
            assert await page.evaluate(live) == 1
            await wait_until(page, "silence gives up, not waiting for the name", idle,
                             timeout=10000)
            await wait_until(page, "no stream after silence", f"() => ({live})() === 0")

            # A second press while it listens: done, microphone closed, 🎤 still off.
            await page.evaluate(press(6))
            await wait_until(page, "a press listens again", _LISTENING)
            # The second is the earbuds' double press on the open microphone: a
            # call-link drop, which ends the message as a key does.
            await page.evaluate(press(7, call=True))
            await wait_until(page, "the second press ends it", idle)
            await wait_until(page, "no stream after the second press",
                             f"() => ({live})() === 0")
            assert not await page.evaluate(hears)

            # "Send press log" asks the app for its records; a collection with no key
            # in it is logged with how things stand now.
            logs.clear()
            item = page.locator("form.inject-form [data-voice-press-log]")
            for _ in range(3):
                await _hold(page, page.locator("form.inject-form [data-voice-mic]"))
                if await item.is_visible():
                    break
            await item.click()
            await _until(page, "the app is asked for its records",
                         lambda: "agentdeck-app-press-log" in logs)
            await page.evaluate("""document.dispatchEvent(new CustomEvent(
                'agentdeck-app-press-log', {detail: {log: [], now: {at: Date.now(),
                what: 'collected: session on, presses wanted', audio: 'normal',
                route: 'AirPods Pro (8)'}}}))""")
            await _until(page, "the collection is logged",
                         lambda: any(r.get("what", "").startswith("collected") for r in rows))

            # 🎧 off ends voice mode, and the app is told it wants no presses.
            await page.locator("form.inject-form [data-voice-button]").click()
            await wait_until(page, "🎧 off ends it", f"() => !({_VOICE_STATE})()")
            await _until(page, "the app is told to stop",
                         lambda: "agentdeck-app-presses:0" in logs)
            # 🎤 tapped with 🎧 off: a press ends that message, and voice mode then rests
            # for the next press rather than ending.
            await page.locator("form.inject-form [data-voice-mic]").click()
            await wait_until(page, "🎤 listens with 🎧 off", _LISTENING)
            logs.clear()
            await page.evaluate(press(8))
            await wait_until(page, "it rests rather than ending voice mode", idle,
                             timeout=10000)
            await page.evaluate(press(9))
            await wait_until(page, "a press with 🎧 off listens", _LISTENING)
            await wait_until(page, "silence rests again", idle, timeout=10000)
            assert "agentdeck-app-presses:0" not in logs
            # Off in 🎤's menu ends it then.
            await _pick(page, "off")
            await wait_until(page, "voice mode is off", f"() => !({_VOICE_STATE})()")
            await _until(page, "the app is told to stop again",
                         lambda: "agentdeck-app-presses:0" in logs)

            # A dead microphone, with silence given a minute so the stalled listener
            # ends it first: it rests, and the microphone is let go of too.
            await page.evaluate("""() => document.querySelector('form.inject-form .voice-control')
                .setAttribute('data-voice-idle-seconds', '60')""")
            await page.locator("form.inject-form [data-voice-button]").click()
            await _pick(page, "off")
            await wait_until(page, "it rests with 🎤 off again", idle)
            await page.evaluate(press(10))
            await wait_until(page, "a press listens on a dead microphone", _LISTENING)
            await page.evaluate("""() => __contexts.forEach((ctx) => {
                ctx.resume = () => Promise.resolve();
                ctx.suspend();
            })""")
            resting = f"() => ({_VOICE_STATE})() === 'resting'"
            await wait_until(page, "a dead microphone rests", resting, timeout=25000)
            stalled = await page.evaluate(_BUBBLE)
            dead_streams = await page.evaluate(live)

            # The first press after that stall listens again, on a working microphone.
            await page.evaluate("() => __contexts.forEach((ctx) => { delete ctx.resume; })")
            await page.evaluate(press(11))
            await wait_until(page, "the first press after a stall listens", _LISTENING)
            await wait_until(page, "its microphone is open", f"() => ({live})() === 1")
            assert "tests" in await says("run the tests")
            await wait_until(page, "no stream after that send", f"() => ({live})() === 0")
            await _until(page, "the last press is logged",
                         lambda: any(r.get("n") == 11 and r.get("source") == "page"
                                     for r in rows))

            # Moved in place to another chat with voice mode on: the app is told again,
            # and no collection is asked for on its own. Then, with voice mode off,
            # "Send press log" collects under the chat on screen.
            logs.clear()
            await page.evaluate("""() => {
                document.querySelector('.transcript[data-session-key]')
                    .dataset.sessionKey = 'codex:test:other';
                document.dispatchEvent(new Event('agentdeck:session-navigation'));
            }""")
            await wait_until(page, "voice mode came along", f"() => !!({_VOICE_STATE})()")
            await page.locator("form.inject-form [data-voice-button]").click()
            await wait_until(page, "voice mode is off once more", f"() => !({_VOICE_STATE})()")
            await _until(page, "the app is told it wants no presses",
                         lambda: "agentdeck-app-presses:0" in logs)
            unasked = list(asked)
            for _ in range(3):
                await _hold(page, page.locator("form.inject-form [data-voice-mic]"))
                if await item.is_visible():
                    break
            await item.click()
            await _until(page, "the app is asked once more", lambda: len(asked) == 2)
            await page.evaluate("""() => document.dispatchEvent(new CustomEvent(
                'agentdeck-app-press-log', {detail: {log: [], now: {at: Date.now(),
                what: 'collected: on the other chat', audio: 'normal',
                route: 'AirPods Pro (8)'}}}))""")
            await _until(page, "both collections are logged",
                         lambda: sum(str(w).startswith("collected:") for _k, w in keyed) == 2)
        finally:
            await browser.close()
    assert always == [True, "listening"]
    assert pending == [0, True]
    assert cut_sends == [1, True, True]
    assert stalled == "Listening stopped · tap 🎤"
    assert dead_streams == 0
    page_rows = {r["n"]: r["what"] for r in rows if r.get("source") == "page"}
    assert page_rows.pop(31) == "finished the message"
    assert page_rows.pop(32) == "ignored: a message is being sent"
    assert page_rows.pop(41) == "ignored: call link with the microphone closed"
    assert page_rows[1] == "listening (was waiting)", page_rows
    assert page_rows[2] == "listening (was speaking)"
    assert page_rows[3] == "finished the message"
    assert page_rows[7] == page_rows[8] == "finished the message"
    assert [r["what"] for r in rows if r.get("source") == "app" and r.get("n") == 1] == [
        "key received"]
    assert not any(str(w).startswith("ignored") for w in page_rows.values()), page_rows
    # A collection's own row carries no press number of its own.
    assert {r.get("n") for r in rows if r.get("what", "").startswith("collected")} == {None}
    # Only the two "Send press log" taps asked the app: none on a voice-mode change.
    assert unasked == [1]
    assert [(k, w) for k, w in keyed if str(w).startswith("collected: ")] == [
        ("codex:test:sid", "collected: session on, presses wanted"),
        ("codex:test:other", "collected: on the other chat")]


@pytest.mark.browser
async def test_the_apps_voice_shortcut_opens_a_chat_with_voice_mode_on(tmp_path):
    """The Android app's "Deck chat 🎙" shortcut opens the deck chat with `?voice=on`
    (#4978): once the app has answered, voice mode starts with no tap, 🎧 on and 🎤
    waiting for "Hey Jarvis", or listening as 🎤 last did in the tab. The flag leaves
    the address at once, so a reload after 🎧 was turned off leaves it off."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    def answer(seq):
        return ("document.dispatchEvent(new CustomEvent('agentdeck-app-background-voice',"
                f"{{detail: {{allowed: true, seq: {seq}}}}}))")

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(
            playwright, base_url, phone=False, agent_suffix=" AgentDeckApp/514241")
        logs = []
        page.on("console", lambda message: logs.append(message.text))
        try:
            await page.goto(f"{base_url}/sessions/codex:test:sid?voice=on")
            await _until(page, "the page says it listens",
                         lambda: "agentdeck-app-voice-ready" in logs)
            assert await page.evaluate("() => location.search") == ""
            await page.evaluate(answer(1))
            # 🎧 on, and 🎤 waiting for "Hey Jarvis": nothing heard is sent unasked.
            await wait_until(page, "voice mode waits for its name with no tap",
                             f"() => ({_VOICE_STATE})() === 'waiting'")
            assert await page.locator(
                "form.inject-form [data-voice-button]").get_attribute("aria-pressed") == "true"
            assert await page.locator(
                "form.inject-form [data-voice-mic]").get_attribute("data-voice-hears") == ""

            # Opened again with After replies picked meanwhile: it keeps it.
            await _listen_on(page)
            await wait_until(page, "it listens to everything", _LISTENING)
            logs.clear()
            await page.goto(f"{base_url}/sessions/codex:test:sid?voice=on")
            await _until(page, "the page says it listens again",
                         lambda: "agentdeck-app-voice-ready" in logs)
            await page.evaluate(answer(2))
            await wait_until(page, "it listens to everything again", _LISTENING)

            # 🎧 off, then a reload: the flag is gone, so it stays off.
            await page.locator("form.inject-form [data-voice-button]").click()
            await wait_until(page, "voice mode is off", f"() => !({_VOICE_STATE})()")
            logs.clear()
            await page.reload()
            await _until(page, "the reloaded page says it listens",
                         lambda: "agentdeck-app-voice-ready" in logs)
            await page.evaluate(answer(3))
            await page.wait_for_timeout(1000)
            assert not await page.evaluate(_VOICE_STATE)
        finally:
            await browser.close()


@pytest.mark.browser
async def test_host_listening_pauses_when_a_background_tab_loses_its_audio(tmp_path):
    """A phone suspends a hidden tab's audio: the host recording gets no samples, and
    voice mode pauses with the background reason instead of seeming to listen
    (#3408 with #3409). Before that, a short reply read while hidden waits out a
    restarting speech service to its last retry rather than pausing (#3424 review)."""
    import json

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    wav = _silent_wav()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(
            """(() => {
              const Real = window.AudioContext;
              window.__contexts = [];
              window.AudioContext = class extends Real {
                constructor(...a) { super(...a); window.__contexts.push(this); }
              };
            })();"""
        )
        page = await context.new_page()

        says = []

        async def say(route):
            says.append(json.loads(route.request.post_data)["text"])
            if says[-1] == "OK." and says.count("OK.") <= 3:
                await route.fulfill(status=503, body="{}", content_type="application/json")
                return
            await route.fulfill(status=200, body=wav, content_type="audio/wav")

        await page.route("**/api/speech/say", say)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await _voice_on(page)
        await wait_until(page, "it listens through the host", """() => document
            .querySelector('[data-voice-button]').getAttribute('data-voice-state')
            === 'listening' && window.__mic""")
        await page.evaluate(
            """() => {
              Object.defineProperty(document, 'hidden', { value: true, configurable: true });
              document.dispatchEvent(new Event('visibilitychange'));
            }"""
        )
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.evaluate(_TURN + "(['idle', '🔊 OK.'])")
        await wait_until(page, "the short reply was read on the last retry", """() =>
            document.querySelector('[data-voice-button]').getAttribute('data-voice-state')
            === 'listening' && document.querySelector('.voice-control .speech-status')
            .textContent === 'Listening…'""", timeout=16000)
        await page.evaluate(
            """() => {
              Object.defineProperty(document, 'hidden', { value: false, configurable: true });
              document.dispatchEvent(new Event('visibilitychange'));
            }"""
        )
        await page.evaluate(
            """() => {
              Object.defineProperty(document, 'hidden', { value: true, configurable: true });
              document.dispatchEvent(new Event('visibilitychange'));
              __contexts.forEach((ctx) => ctx.suspend());
            }"""
        )
        await wait_until(page, "it paused with the reason", """() => document
            .querySelector('[data-voice-button]').getAttribute('data-voice-state')
            === 'resting'""", timeout=8000)
        got = await page.evaluate(
            """() => [document.querySelector('[data-voice-button]').getAttribute('aria-pressed'),
                      document.querySelector('.voice-control .speech-status').textContent]"""
        )
        await browser.close()

    assert says.count("OK.") == 4
    assert got == ["true", "Paused · can’t listen in background"]


@pytest.mark.browser
async def test_voice_mode_is_quiet_while_the_agent_works(tmp_path):
    """While the agent works, voice mode plays no tick between its spoken lines: the
    soft tick every 5 s (#4364) was taken out on the owner's word (#4513). Its beeps
    stay loud enough to hear across a kitchen."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    wav = _silent_wav()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(_TONES)
        # The peak each tone ramps to.
        await context.add_init_script(
            """(() => {
              window.__peaks = [];
              const ramp = AudioParam.prototype.exponentialRampToValueAtTime;
              AudioParam.prototype.exponentialRampToValueAtTime = function (value, at) {
                if (value > 0.001) window.__peaks.push(value);
                return ramp.call(this, value, at);
              };
            })();"""
        )
        page = await context.new_page()
        await page.route("**/api/speech/say", lambda route: route.fulfill(
            status=200, body=wav, content_type="audio/wav"))
        await page.route("**/api/voice/narrate", lambda route: route.fulfill(status=204))
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.evaluate(_QUIET + "('600 600')")
        await _voice_on(page)
        await wait_until(page, "it listens", f"() => ({_VOICE_STATE})() === 'listening'",
                         timeout=6000)
        before = await page.evaluate("__tones.length")
        await page.evaluate(_TURN + "(['thinking', null])")
        await page.wait_for_timeout(6500)
        tones = await page.evaluate(f"__tones.slice({before})")
        peaks = await page.evaluate("__peaks")
        await browser.close()

    assert 520 not in tones
    assert peaks and set(peaks) == {0.6}


@pytest.mark.browser
async def test_a_microphone_granted_after_a_mute_is_let_go_of_at_once(tmp_path):
    """The microphone opens with the 🎤 tap and may answer late; 🎤 tapped off meanwhile,
    the late stream is stopped rather than left recording (#3409 review, #3540). It
    opens plain, and a Bluetooth headset connecting swaps in a stream opened for it
    while listening goes on (#3842)."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    wav = _silent_wav()
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        # The permission answers only when the test says so.
        await context.add_init_script(
            """(() => {
              const open = navigator.mediaDevices.getUserMedia;
              navigator.mediaDevices.getUserMedia = (c) => new Promise((resolve) => {
                window.__grant = () => open(c).then(resolve);
              });
            })();"""
        )
        page = await context.new_page()

        async def say(route):
            await route.fulfill(status=200, body=wav, content_type="audio/wav")

        await page.route("**/api/speech/say", say)
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await _voice_on(page)
        state = ("() => document.querySelector('[data-voice-button]')"
                 ".getAttribute('data-voice-state')")
        await wait_until(page, "it listens, the microphone still pending",
                         f"() => ({state})() === 'listening' && window.__grant && !window.__mic")
        await _pick(page, "off")
        await wait_until(page, "listening is off", f"() => ({state})() === 'idle'")
        await page.evaluate("__grant()")
        await wait_until(page, "the late stream arrived", "() => !!window.__mic")
        await page.wait_for_timeout(200)
        got = await page.evaluate(
            f"() => [({state})(), __mic.stream.getTracks().map((t) => t.readyState)]")

        # Opened plain, so the phone stays out of call mode; a Bluetooth headset that
        # connects swaps in a stream opened for it, under the same listening (#3842).
        await page.evaluate("window.__grant = null")
        await _listen_on(page)
        await wait_until(page, "it asks for the microphone again", "() => !!window.__grant")
        await page.evaluate("__grant()")
        await wait_until(page, "the plain stream arrived",
                         "() => __mic.stream.getTracks()[0].readyState === 'live'")
        # Two changes at once ask once; the headset leaving asks plain again.
        change = """(list) => { window.__old = __mic.stream; window.__grant = null;
            __devices = list.map(([label, deviceId]) => ({ kind: 'audioinput', label, deviceId }));
            navigator.mediaDevices.dispatchEvent(new Event('devicechange'));
            navigator.mediaDevices.dispatchEvent(new Event('devicechange')); }"""
        swapped = []
        # A car's Bluetooth microphone, then AirPods put in beside it: the same call
        # mode, but the AirPods are asked for by their device (#4249). Then none.
        car = ["Bluetooth headset", "car"]
        both = [car, ["AirPods Pro", "pods"]]
        for devices in ([car], both, []):
            await page.evaluate(change, devices)
            await wait_until(page, "it asks for the other microphone", "() => !!window.__grant")
            await page.evaluate("__grant()")
            await wait_until(page, "the old stream was let go of",
                             "() => __old.getTracks()[0].readyState === 'ended'")
            await page.wait_for_timeout(200)
            swapped.append(await page.evaluate(
                f"() => [({state})(), __mic.stream.getTracks()[0].readyState]"))
            if devices is both:
                # The same AirPods listed again, in another order and with Chrome's
                # "default" entry first, swap nothing.
                await page.evaluate(change, [["Default - AirPods Pro", "default"], *both[::-1]])
                await page.wait_for_timeout(300)
                swapped.append(await page.evaluate("() => !!window.__grant"))
        # With 🎤 off, a headset connecting opens nothing.
        await _pick(page, "off")
        await page.evaluate(change, [car])
        await page.wait_for_timeout(300)
        asked = await page.evaluate("[!!window.__grant, __asked.slice(1), __liveAtOpen.slice(1)]")
        await browser.close()

    assert got == ["idle", ["ended"]]
    plain = {"echoCancellation": False, "noiseSuppression": False, "autoGainControl": False}
    headset = {"echoCancellation": True, "noiseSuppression": True, "autoGainControl": True}
    live = ["listening", "live"]
    assert swapped == [live, live, False, live]
    car, pods = ({**headset, "deviceId": {"exact": name}} for name in ("car", "pods"))
    assert asked == [False, [plain, car, pods, plain], [0, 0, 0, 0]]



def test_phrases_kept_at_once_lose_no_line(tmp_path):
    """Kept phrases (#3934): each runs in its own thread, and one rewriting the log to
    expire old lines must not drop a line another appends meanwhile."""
    import threading

    from agentdeck.web import routes_speech

    rush = tmp_path
    (rush / "kept.jsonl").write_text(json.dumps({"at": 1.0, "id": "old"}) + "\n")
    writers = [
        threading.Thread(
            target=routes_speech._write_kept, args=(rush, {"id": f"r{n}"}, b"RIFF", 86400)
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
    # The copied tests of a word's language are voice mode's own.
    js = (Path(__file__).resolve().parents[1] / "src/agentdeck/web/static/voice_mode.js")
    js = js.read_text()
    for name in ("FI_WORDS", "EN_WORDS", "FI_SHAPE", "EN_SHAPE"):
        assert f"var {name} = /{getattr(bench, name).pattern}/;" in js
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


@pytest.mark.browser
async def test_voice_mode_sends_words_heard_just_before_a_question_box(tmp_path):
    """Words for the chat said just before a question box opens are sent, not let go
    of, and the box is still asked and answered (#5165: 🎤 listening, the words
    were neither sent nor left in the draft). Two windows: the phrase still with a
    slow host, whose words the box waits for, and the second before their send."""
    import asyncio
    import json
    import re
    import struct

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    app = _web_app(tmp_path, max_message_chars=1000)
    app.state.templates.env.globals["host_speech"] = True
    app.state.templates.env.globals["speech_language"] = "auto"
    app.state.templates.env.globals["voice_idle_seconds"] = 300
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            viewport={"width": 360, "height": 780}, service_workers="block"
        )
        await context.add_init_script(_NO_RECOGNITION)
        await context.add_init_script(_FAKE_MICROPHONE)
        await context.add_init_script(_TONES)
        page = await context.new_page()
        sent, heard = [], []
        host = {"slow": 0.0, "word": ""}

        async def inject(route):
            sent.append(unquote_plus(route.request.post_data or ""))
            await route.fulfill(
                status=202, body='<div id="inject-result" class="inject-result"></div>',
                content_type="text/html", headers={"X-AgentDeck-Action-State": "accepted"},
            )

        async def transcribe(route):
            body = route.request.post_data_buffer[44:]
            peak = max((abs(s) for (s,) in struct.iter_unpack("<h", body)), default=0)
            words = "alpha" if peak > 13000 else "bravo" if peak > 7000 else ""
            if words:
                heard.append(words)
            # The noise check (`probe`) is answered at once, so only the phrase the
            # box waits for is slow.
            probe = "source=probe" in route.request.url
            if peak > 500 and (words or "noise") == host["word"] and not probe:
                await asyncio.sleep(host["slow"])
            await route.fulfill(status=200, content_type="application/json",
                                body=json.dumps({"text": words, "language": "en"}))

        await page.route("**/sessions/codex:test:sid/inject", inject)
        await page.route("**/api/speech/transcribe*", transcribe)
        await page.route("**/api/speech/say", lambda route: route.fulfill(
            status=200, body=_silent_wav(), content_type="audio/wav"))
        await page.route("**/api/voice/narrate", lambda route: route.fulfill(status=204))
        await page.route("**/api/voice/heard", lambda route: route.fulfill(status=503))
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.locator("form.inject-form [data-voice-button]").wait_for(state="visible")
        await _listen_on(page)
        listening = """() => document.querySelector('[data-voice-button]')
            .getAttribute('data-voice-state') === 'listening'"""
        await wait_until(page, "it listens", listening)

        def said():
            return re.findall(r"alpha|bravo", " ".join(sent))

        # The words in the second before their send; the phrase still with a slow
        # host; and noise after the words, slow on the host, whose check for words
        # (2 s into it, 1 s after the box) finds none before the phrase is back: it
        # must not send them and stop the phrase the box waits for (#5165 review).
        rounds = (("q-second", [[0.5, 500]], "", 0),
                  ("q-host", [[0.5, 500]], "alpha", 300),
                  ("q-noise", [[0.5, 500], [0, 900], [0.04, 5000]], "noise", 1500))
        for key, steps, slow, after in rounds:
            await wait_until(page, f"it listens before {key}", listening, timeout=15000)
            await page.wait_for_timeout(1000)
            sent.clear()
            heard.clear()
            host["slow"], host["word"] = 3.0, slow
            await page.evaluate(f"__mic.steps({steps})")
            for _ in range(50):
                if heard:
                    break
                await page.wait_for_timeout(100)
            assert heard == ["alpha"], (key, heard)
            if not after:
                # Back from the host, inside the second before the send.
                await wait_until(page, "the words are in the draft", """() =>
                    document.querySelector('form.inject-form textarea').value
                      .includes('alpha')""")
            await page.wait_for_timeout(after or 300)
            await page.evaluate("""() => { const slot = document.getElementById(
                  'pending-interaction-slot');
                slot.innerHTML = '<div id="pending-interaction"><h2>Pick</h2>'
                  + '<form data-interaction-kind="question">'
                  + '<input type="hidden" name="interaction_id" value="KEY">'
                  + '<fieldset><p class="interaction-prompt">Which one?</p>'
                  + '<label><input type="radio" name="a" value="Bravo">'
                  + '<strong>Bravo</strong></label></fieldset></form></div>';
                slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
                }""".replace("KEY", key))
            if slow == "noise":
                # The check for words is back by now; the phrase is not.
                await page.wait_for_timeout(1500)
                assert not sent, (key, sent)
            for _ in range(100):
                if sent:
                    break
                await page.wait_for_timeout(100)
            assert said() == ["alpha"] and len(sent) == 1, (key, sent, heard)
            # The box is listened to once the send is through, and its answer is not
            # sent to the chat.
            await wait_until(page, "the box is listened to", listening, timeout=10000)
            await page.wait_for_timeout(1000)
            await page.evaluate("__mic.steps([[0.3, 500]])")
            await wait_until(page, "the box's answer is picked", """() => !!document
                .querySelector('#pending-interaction input[value="Bravo"]:checked')""",
                             timeout=10000)
            assert said() == ["alpha"] and len(sent) == 1, (key, sent)
            await page.evaluate("""() => { const slot = document.getElementById(
                  'pending-interaction-slot');
                slot.innerHTML = '';
                slot.dispatchEvent(new CustomEvent('htmx:sseMessage', { bubbles: true }));
                }""")
        await browser.close()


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
