"""The page of the deck chat's voice conversation (#5767, `voice_talk.js`), against a
stand-in for the socket. The real socket and engine are in `test_voice_talk.py`."""

import base64
import json
import time

import pytest
from test_composer_speech import (
    _BUBBLE,
    _LISTENING,
    _hold,
    _host_voice_app,
    _silent_wav,
    _voice_page,
)

pytest.importorskip("playwright")
pytestmark = pytest.mark.browser

_ON = "document.documentElement.classList.contains('voice-on')"


class _Line:
    """The server's end of `/api/voice/talk`: every line the page opened, what it sent."""

    def __init__(self, page):
        self.page, self.lines, self.urls, self.told = page, [], [], []
        self.loud, self.sounds, self.answers = False, 0, True
        self.size, self.before_played = 0, []

    async def install(self):
        await self.page.route_web_socket("**/api/voice/talk*", self._opened)

    def _opened(self, line):
        self.lines.append(line)
        self.urls.append(line.url)
        line.on_message(self._heard)
        if not self.answers:
            return
        self.send({"type": "started", "id": "talk-1", "fresh": len(self.lines) == 1})
        self.send({"type": "listening"})

    def _heard(self, message):
        if isinstance(message, str):
            self.told.append(json.loads(message))
            if self.told[-1]["type"] == "played":
                self.before_played.append(self.size)
        else:
            self.loud = any(message)
            self.sounds += 1
            self.size = len(message)

    def send(self, message):
        self.lines[-1].send(json.dumps(message))

    def say(self, n, text, seconds=0.2):
        wav = base64.b64encode(_silent_wav(seconds=seconds)).decode()
        self.send({"type": "say", "n": n, "text": text, "wav": wav})


def _deck_app(tmp_path):
    """The test chat as the deck chat, and another chat beside it."""
    from dataclasses import replace

    from agentdeck import meta_chat

    app = _host_voice_app(tmp_path, max_message_chars=1000)
    state = app.state.app_state
    state.update_session(
        replace(state.sessions["codex:test:sid"], key="codex:test:other", session_id="other")
    )
    app.state.db.record_deck_chat_start("deck-token", meta_chat.FIRST)
    state.budget_db.record_session_token("deck-token", "codex:test:sid")
    return app


async def _until(page, what, ready):
    for _ in range(100):
        if ready():
            return
        await page.wait_for_timeout(50)
    raise AssertionError(what)


async def test_the_headphones_open_a_conversation_that_plays_stops_and_mutes(tmp_path):
    """🎧 in the deck chat streams the microphone and plays what comes back: "played" for a
    sentence heard to its end, none for one stopped. 🎤 mutes, 🎧 ends it."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url)
        line = _Line(page)
        await line.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        mic = page.locator("form.inject-form [data-voice-mic]")
        await button.click()
        await wait_until(page, "it listens", _LISTENING)
        assert "session=codex%3Atest%3Asid" in line.urls[0] and "resume=&" in line.urls[0]
        # It listens while it talks, so the phone must take its own sound out.
        assert (await page.evaluate("__asked[0]"))["echoCancellation"] is True
        await page.evaluate("__mic.level(0.5)")
        await _until(page, "the sound arrives", lambda: line.loud)
        assert {"type": "interrupts", "on": True} in line.told

        line.say(1, "Two works wait for you.")
        await _until(page, "heard to its end", lambda: {"type": "played", "n": 1} in line.told)
        # Before it goes the sound the page still held, less than a whole message of it.
        for n in range(10, 20):
            line.say(n, "Yes.", seconds=0.1)
            await _until(page, "heard", lambda n=n: {"type": "played", "n": n} in line.told)
        assert any(0 < size < 1024 for size in line.before_played)
        line.say(2, "The first one is long.", seconds=20)
        await wait_until(page, "it speaks", f"() => {_BUBBLE} === 'The first one is long.'")
        line.send({"type": "stop"})
        line.send({"type": "hearing", "on": True, "duck": False})
        await wait_until(page, "it stops and hears", _LISTENING)
        line.say(3, "Sorry, go on.")
        await _until(page, "the next is heard", lambda: {"type": "played", "n": 3} in line.told)
        assert {"type": "played", "n": 2} not in line.told
        # A noise with no words in it: nothing is being thought about.
        line.send({"type": "hearing", "on": False, "duck": False})
        await wait_until(page, "it thinks", f"() => {_BUBBLE} === 'Thinking…'")
        line.send({"type": "status", "text": "no_words"})
        await wait_until(page, "it listens again", f"() => {_BUBBLE} === 'Listening'")

        # A headset put in, and then gone: each change of microphone leaves a gap, and the
        # server is told, so that it does not take it for silence.
        off = {"type": "mic_off"}
        await page.evaluate("""() => {
            __devices = [{ kind: 'audioinput', label: 'AirPods', deviceId: 'pods' }];
            navigator.mediaDevices.dispatchEvent(new Event('devicechange')); }""")
        await wait_until(page, "the headset's is opened", "() => __asked.length === 2")
        await _until(page, "the server is told", lambda: off in line.told)
        await wait_until(
            page, "one is open", "() => __streams.filter((s) => s.active).length === 1"
        )
        line.told.clear()
        await page.evaluate("""() => { __devices = [];
            const track = __streams[1].getAudioTracks()[0];
            track.stop(); track.dispatchEvent(new Event('ended')); }""")
        await wait_until(page, "a plain one is opened", "() => __asked.length === 3")
        await _until(page, "the server is told", lambda: off in line.told)
        await _until(page, "it comes back", lambda: len(line.lines) == 2)
        await wait_until(page, "it listens", _LISTENING)
        line.told.clear()

        await mic.click()
        # Off is off: the microphone is closed, and the server does not take it for silence.
        await _until(page, "the server is told", lambda: off in line.told)
        assert await page.evaluate("__streams.every((s) => !s.active)")
        assert not await mic.evaluate("el => el.hasAttribute('data-voice-hears')")
        assert await page.evaluate(_BUBBLE) == "Microphone off · tap 🎤"
        # What it says is still told to be over: there is no sound for that to wait behind.
        line.say(4, "Still here.")
        await _until(page, "it is told", lambda: {"type": "played", "n": 4} in line.told)
        before = line.sounds
        # Permission taken away while the browser still opens it: what comes is closed again.
        await page.evaluate("""() => { const ask = navigator.mediaDevices.getUserMedia;
            window.__late = () => { navigator.mediaDevices.getUserMedia = ask; __give(); };
            navigator.mediaDevices.getUserMedia = async function (wanted) {
                await new Promise((give) => { window.__give = give; });
                return ask.call(navigator.mediaDevices, wanted); }; }""")
        await mic.click()
        await wait_until(page, "the browser is asked", "() => !!window.__give")
        app = "document.dispatchEvent(new CustomEvent('agentdeck-app-background-voice',"
        await page.evaluate(app + " {detail: {allowed: false}}))")
        await page.evaluate("__late()")
        await page.wait_for_timeout(300)
        assert await page.evaluate("__streams.every((s) => !s.active)")
        assert line.sounds == before
        await page.evaluate(app + " {detail: {allowed: true}}))")
        await _until(page, "sound again", lambda: line.sounds > before)
        await page.evaluate("__mic.level(0.5)")
        await _until(page, "heard again", lambda: line.loud)

        # A deploy's reload waits, and voice mode never ran beside it.
        assert await page.evaluate("AgentDeckVoiceHoldsReload()")
        assert host.said == [] and host.phrases == []
        await button.click()
        await wait_until(page, "it is off", f"() => !{_ON}")
        await _until(page, "the server is told", lambda: {"type": "end"} in line.told)
        assert await page.evaluate("__streams.every((s) => !s.active)")
        await browser.close()


async def test_it_waits_for_its_name_or_a_tap_after_eight_quiet_seconds(tmp_path):
    """Resting (the server decides when): shown as waiting, a tap asks to talk instead of
    muting, and only what is louder than the room is sent, with what came just before it."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        line = _Line(page)
        await line.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        mic = page.locator("form.inject-form [data-voice-mic]")
        await page.locator("form.inject-form [data-voice-button]").click()
        await wait_until(page, "it listens", _LISTENING)
        line.send({"type": "resting", "beep": True})
        waits = f"() => {_BUBBLE} === 'Say “Hey Jarvis” or tap 🎤'"
        await wait_until(page, "it waits", waits)
        assert await mic.get_attribute("data-voice-state") == "waiting"
        assert await page.evaluate("__streams.some((s) => s.active)")
        await page.wait_for_timeout(1800)  # the end of what was being said is sent
        line.sounds, line.loud = 0, False
        await page.wait_for_timeout(1000)
        assert line.sounds == 0
        await page.evaluate("__mic.level(0.5)")
        await _until(page, "a voice is sent", lambda: line.loud)
        assert line.sounds > 30  # with the second before it
        await page.evaluate("__mic.level(0.1)")  # a steady noise becomes the room
        await page.wait_for_timeout(5500)
        line.sounds = 0
        await page.wait_for_timeout(500)
        assert line.sounds == 0
        await page.evaluate("__mic.level(0)")

        line.sounds, began = 0, time.monotonic()
        line.send({"type": "awake", "beep": True})
        await wait_until(page, "it listens", _LISTENING)
        await page.wait_for_timeout(300)  # what the room said before is not sent with it
        assert line.sounds * 0.032 < time.monotonic() - began + 0.5
        line.sounds = 0
        await _until(page, "all sound is sent again", lambda: line.sounds > 60)

        listen, off = {"type": "listen"}, {"type": "mic_off"}
        line.send({"type": "resting", "beep": True})
        await wait_until(page, "it waits", waits)
        await mic.click()
        await _until(page, "it asks to talk", lambda: listen in line.told)
        assert off not in line.told
        line.send({"type": "awake", "beep": True})
        await wait_until(page, "it listens", _LISTENING)
        # Turned off, it says so also while the server rests, and turned on it asks to talk.
        await mic.click()
        await _until(page, "the microphone is off", lambda: off in line.told)
        line.send({"type": "resting", "beep": True})
        line.told.clear()
        await page.wait_for_timeout(200)
        assert await page.evaluate(_BUBBLE) == "Microphone off · tap 🎤"
        # A line that comes back says so again, or the server would wait for sound to count.
        await line.lines[-1].close()
        await _until(page, "it is told on the new line", lambda: off in line.told)
        assert len(line.lines) == 2
        await mic.click()
        await _until(page, "it asks to talk", lambda: listen in line.told)
        # A reply read while it rested, and a page that comes back to one resting.
        # One that rests makes no sound when its line is lost and comes back.
        await page.evaluate("""() => { window.__tones = 0;
            const make = AudioContext.prototype.createOscillator;
            AudioContext.prototype.createOscillator = function () {
                __tones += 1; return make.call(this); }; }""")
        line.send({"type": "resting", "beep": False})
        await wait_until(page, "it waits", waits)
        await line.lines[-1].close()
        await _until(page, "a third line", lambda: len(line.lines) == 3)
        await wait_until(page, "it listens", _LISTENING)
        assert await page.evaluate("__tones") == 0
        line.send({"type": "awake", "beep": False})
        line.say(1, "One work waits for you.")
        await _until(page, "it is heard", lambda: {"type": "played", "n": 1} in line.told)
        await wait_until(page, "it listens", _LISTENING)
        await browser.close()


async def test_a_headset_press_in_the_app_always_opens_the_listening(tmp_path):
    """#6103: the app was asked for presses only while voice mode ran, so in a conversation
    a press did nothing."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    def event(name, detail):
        return f"document.dispatchEvent(new CustomEvent('{name}', {{detail: {detail}}}))"

    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(
            playwright, base_url, agent_suffix=" AgentDeckApp/514241"
        )
        logs, line = [], _Line(page)
        page.on("console", lambda message: logs.append(message.text))
        await line.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        await page.evaluate(event("agentdeck-app-background-voice", "{allowed: true, seq: 1}"))
        button = page.locator("form.inject-form [data-voice-button]")
        await button.click()
        await wait_until(page, "it listens", _LISTENING)
        await _until(page, "presses are wanted", lambda: "agentdeck-app-presses:1" in logs)
        press = {"type": "press"}
        on_the_link = event("agentdeck-app-press", "{n: 1, call: true, log: []}")
        line.send({"type": "resting", "beep": True})
        await wait_until(page, "it waits", f"() => /^Say/.test({_BUBBLE})")
        await page.wait_for_timeout(1800)
        await page.evaluate(on_the_link)
        await _until(page, "it asks to be heard", lambda: press in line.told)
        line.send({"type": "awake", "beep": True})
        await _until(
            page, "what stayed under the limit is told",
            lambda: any(told["type"] == "kept_back" for told in line.told),
        )
        # With 🎤 off a drop of the call link is another call's; the key opens it.
        await page.locator("form.inject-form [data-voice-mic]").click()
        await wait_until(page, "it is closed", "() => __streams.every((s) => !s.active)")
        line.told.clear()
        await page.evaluate(on_the_link)
        await page.wait_for_timeout(200)
        assert await page.evaluate("__streams.every((s) => !s.active)")
        await page.evaluate(event("agentdeck-app-press", "{n: 2, call: false, log: []}"))
        await wait_until(page, "it is open", "() => __streams.some((s) => s.active)")
        # It stops a reading too, and one made while the line is lost is told once it is back.
        await _until(page, "the press is told", lambda: press in line.told)
        line.told.clear()
        await line.lines[0].close()
        await wait_until(page, "it is lost", f"() => /^Connection lost/.test({_BUBBLE})")
        await page.evaluate(event("agentdeck-app-press", "{n: 3, call: false, log: []}"))
        await _until(page, "it is told on the new line", lambda: press in line.told)
        assert len(line.lines) == 2 and line.told.count(press) == 1
        await button.click()
        await wait_until(page, "it is off", f"() => !{_ON}")
        await _until(page, "no more presses", lambda: "agentdeck-app-presses:0" in logs)
        await browser.close()


async def test_a_lost_line_comes_back_and_a_page_load_takes_the_conversation_up(tmp_path):
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        line = _Line(page)
        await line.install()
        # The address the Android app's shortcut opens talks with no tap (#4978).
        await page.goto(f"{base_url}/sessions/codex:test:sid?voice=on")
        assert await page.evaluate("location.search") == ""
        button = page.locator("form.inject-form [data-voice-button]")
        await wait_until(page, "it listens", _LISTENING)
        await line.lines[0].close()
        await _until(page, "a second line", lambda: len(line.lines) == 2)
        await wait_until(page, "it listens again", _LISTENING)
        # Sound that cannot get through counts as a lost line, never as a hole in it.
        # Eight seconds' worth, after the server stood still, is still only late.
        await page.evaluate("""() => { const send = WebSocket.prototype.send; let stuck = null;
            window.__behind = 260000;
            WebSocket.prototype.send = function (data) {
                if (!stuck) Object.defineProperty(
                    stuck = this, 'bufferedAmount', {get: () => window.__behind});
                return send.call(this, data); }; }""")
        await page.wait_for_timeout(300)
        assert len(line.lines) == 2
        await page.evaluate("window.__behind = 450000")
        await wait_until(page, "it is lost", f"() => /^Connection lost/.test({_BUBBLE})")
        await _until(page, "a third line", lambda: len(line.lines) == 3)
        await wait_until(page, "it listens once more", _LISTENING)
        await page.reload()
        await _until(page, "a fourth line", lambda: len(line.lines) == 4)
        await wait_until(page, "it listens after the load", _LISTENING)
        assert all("resume=talk-1" in url for url in line.urls[1:])
        # Each says why the one before was lost (#6103); a page load lost none.
        assert "lost=" in line.urls[1] and "away=" in line.urls[1]
        assert "lost=sound+stuck" in line.urls[2] and "lost=" not in line.urls[3]
        # Another phone takes it; what was not sent is said with it.
        line.send({"type": "ended", "reason": "taken", "text": "Not sent."})
        await wait_until(page, "it ends", f"() => !{_ON}")
        assert await page.evaluate(_BUBBLE) == "Voice moved to another phone · Not sent."

        # A connection that hangs, opened but never answered, ends after a minute too.
        await page.clock.install()
        line.answers = False
        count = len(line.lines)
        await button.click()
        await _until(page, "a line", lambda: len(line.lines) == count + 1)
        await page.clock.fast_forward(50_000)
        assert await page.evaluate("AgentDeckVoiceTalk.on()")
        await page.clock.fast_forward(11_000)
        assert not await page.evaluate("AgentDeckVoiceTalk.on()")
        assert await page.evaluate(_BUBBLE) == "Connection lost · voice is off"
        assert await page.evaluate("__streams.every((s) => !s.active)")
        await browser.close()


_VOICE_MODE = f"() => {_ON} && !AgentDeckVoiceTalk.on()"
_LIVE = "__streams.filter((s) => s.active).length"
_JUMP = """(to) => { const slot = document.getElementById('chat-jump-slot');
    slot.innerHTML = '<span data-chat-jump=\\'{"id": "' + to + Math.random() + '",'
      + ' "path": "/sessions/' + to + '", "title": "Other"}\\'></span>';
    slot.dispatchEvent(new CustomEvent('htmx:sseMessage', {bubbles: true})); }"""


async def test_every_start_in_the_deck_chat_is_the_conversation(tmp_path):
    """No switch to voice mode, whatever the device chose before (#6348): 🎧, 🎤, and the way
    back from another chat or the side chat, where voice mode goes on."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(
            playwright, base_url, scripts=("localStorage.setItem('agentdeck:voice-talk-off', '1')",)
        )
        line = _Line(page)
        await line.install()
        deck = f"{base_url}/sessions/codex:test:sid"
        await page.goto(deck)
        button = page.locator("form.inject-form [data-voice-button]")
        mic = page.locator("form.inject-form [data-voice-mic]")
        on = "() => AgentDeckVoiceTalk.on()"
        for start in (button, mic):
            await start.click()
            await wait_until(page, "it listens", _LISTENING)
            assert await page.evaluate(on) and await page.evaluate(_LIVE) == 1
            await _hold(page, mic)
            assert await page.locator("[data-voice-talk-over]").is_visible()
            assert await page.locator("form.inject-form [data-voice-mic-mode]:visible").count() == 0
            await page.keyboard.press("Escape")
            await button.click()
            await wait_until(page, "it is off", f"() => !{_ON}")

        # Another chat, opened in place, goes on in voice mode; the way back is a conversation.
        await button.click()
        await wait_until(page, "it listens", _LISTENING)
        # With "Stay on deck chat" it opens over the deck chat, and the talk goes on.
        await page.evaluate("localStorage.setItem('agentdeck:deck-voice-hold', '1')")
        await page.evaluate(_JUMP, "codex:test:other")
        await page.locator("[data-deck-voice-frame] iframe").wait_for()
        assert await page.evaluate(on)
        await page.locator("[data-deck-voice-close]").click()
        await page.evaluate("localStorage.removeItem('agentdeck:deck-voice-hold')")
        after = "() => JSON.parse(sessionStorage.getItem('agentdeck.voiceCarry')).room === false"
        for load in (False, True):
            await page.evaluate(_JUMP, "codex:test:other")
            await page.wait_for_url("**/sessions/codex:test:other", timeout=15000)
            await wait_until(page, "voice mode goes on there", _VOICE_MODE)
            await wait_until(page, "in After replies there", after)
            assert line.told[-1] == {"type": "end"}
            count = len(line.lines)
            if load:
                await page.goto(deck)
            else:
                await page.evaluate("AgentDeckSessionNavigation.open('/sessions/codex:test:sid')")
            await _until(page, "a new line", lambda count=count: len(line.lines) > count)
            await wait_until(page, "the conversation is back", on)
            await wait_until(page, "it listens", _LISTENING)
            assert await page.evaluate(_LIVE) == 1
            assert await page.evaluate("sessionStorage.getItem('agentdeck.voiceCarry')") is None

        # 🎤 turned off stays off, there and back and through a reload: only a tap opens it.
        muted = f"() => AgentDeckVoiceTalk.on() && ({_BUBBLE}) === 'Microphone off · tap 🎤'"
        await mic.click()
        await wait_until(page, "the microphone is off", muted)
        await page.evaluate(_JUMP, "codex:test:other")
        await page.wait_for_url("**/sessions/codex:test:other", timeout=15000)
        await wait_until(page, "voice mode only reads there", _VOICE_MODE)
        assert await page.evaluate(_LIVE) == 0
        await page.evaluate("AgentDeckSessionNavigation.open('/sessions/codex:test:sid')")
        await wait_until(page, "the conversation is back, microphone off", muted)
        await page.reload()
        await wait_until(page, "and after a reload", muted)
        assert await page.evaluate("__streams.length") == 0
        await mic.click()
        await wait_until(page, "a tap opens it", _LISTENING)

        # The side chat's words are voice mode's; back on the deck chat it is a conversation.
        await button.click()
        await wait_until(page, "it is off", f"() => !{_ON}")
        side = """(mode) => { agentdeckSidePanel.mode = () => mode; document.dispatchEvent(
            new CustomEvent('agentdeck:side-mode', {detail: {mode}})); }"""
        await page.evaluate(side, "side")
        await button.click()
        await wait_until(page, "voice mode for the side chat", _VOICE_MODE)
        await page.evaluate(side, "main")
        # 🎧 alone there never opened the microphone, so neither does the way back.
        await wait_until(page, "the conversation again, microphone off", muted)
        assert await page.evaluate(_LIVE) == 0
        await page.evaluate(side, "side")
        await button.click()
        await button.click()
        await mic.click()
        hearing = f"() => {_LIVE} === 1 && !AgentDeckVoiceTalk.on()"
        await wait_until(page, "🎤 on for the side chat", hearing)
        await page.evaluate(side, "main")
        await wait_until(page, "the conversation again", on)
        await wait_until(page, "it listens", _LISTENING)
        assert await page.evaluate(_LIVE) == 1

        # Opened under a running conversation, also one whose line is being tried again, the
        # side chat ends it and has voice mode; 🎤 is as it was, there and back.
        for lost in (False, True):
            if lost:
                line.answers = False
                await line.lines[-1].close(code=1006)
                await wait_until(page, "it is lost", f"() => ({_BUBBLE}).includes('trying')")
            await page.evaluate(side, "side")
            await wait_until(page, "🎤 goes on for the side chat", hearing)
            count = len(line.lines)
            if lost:
                await page.wait_for_timeout(2000)
                assert len(line.lines) == count
                line.answers = True
            else:
                assert line.told[-1] == {"type": "end"}
            await page.evaluate(side, "main")
            await wait_until(page, "it listens", _LISTENING)
            assert await page.evaluate(_LIVE) == 1
        await mic.click()
        await wait_until(page, "the microphone is off", muted)
        await page.evaluate(side, "side")
        await wait_until(page, "voice mode only reads", _VOICE_MODE)
        assert await page.evaluate(_LIVE) == 0
        await page.evaluate(side, "main")
        await wait_until(page, "the conversation, microphone off", muted)
        await browser.close()


async def test_voice_turned_off_after_the_shortcut_stays_off(tmp_path):
    """The shortcut, with voice mode on in another chat of the tab (#6348 review): what that
    chat carried must not start voice again."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        line = _Line(page)
        await line.install()
        await page.goto(f"{base_url}/sessions/codex:test:other")
        button = page.locator("form.inject-form [data-voice-button]")
        await button.click()
        await wait_until(page, "voice mode is on there", _VOICE_MODE)
        kept = "sessionStorage.getItem('agentdeck.voiceCarry')"
        assert await page.evaluate(kept)
        await page.goto(f"{base_url}/sessions/codex:test:sid?voice=on")
        await wait_until(page, "it listens", _LISTENING)
        assert await page.evaluate(kept) is None
        await button.click()
        await wait_until(page, "it is off", f"() => !{_ON}")
        await page.evaluate("document.body.dispatchEvent(new CustomEvent('htmx:load',"
                            " {bubbles: true, detail: {elt: document.body}}))")
        await page.wait_for_timeout(500)
        assert not await page.evaluate(_ON) and len(line.lines) == 1
        await browser.close()


async def test_a_conversation_the_server_gives_up_starts_again_or_says_it_stopped(tmp_path):
    """Never voice mode in its place (#6348)."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        line = _Line(page)
        await line.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        on = "AgentDeckVoiceTalk.on()"
        await button.click()
        await wait_until(page, "it listens", _LISTENING)
        # Words that cannot be spoken are shown a while first: they may say "not sent".
        gave_up = {"type": "fallback", "reason": "speech", "text": "Not sent.", "wav": ""}
        line.send(gave_up)
        await wait_until(page, "it is shown", f"() => {_BUBBLE} === 'Not sent.'")
        await page.wait_for_timeout(1500)
        assert len(line.lines) == 1 and await page.evaluate(_BUBBLE) == "Not sent."
        # The next cannot listen yet either: asked again without a word, then it listens.
        line.answers = False
        await _until(page, "a new conversation", lambda: len(line.lines) == 2)
        line.send(gave_up)
        await _until(page, "asked again", lambda: len(line.lines) == 3)
        line.answers = True
        line.send(gave_up)
        await wait_until(page, "it listens again", _LISTENING)
        assert len(line.lines) == 4 and await page.evaluate(_LIVE) == 1
        # Each a new one: nothing of the one given up is asked for again.
        assert all("resume=&" in url for url in line.urls)

        # Given up again within the minute, its words are heard and it stays off.
        wav = base64.b64encode(_silent_wav()).decode()
        line.send({**gave_up, "wav": wav})
        await wait_until(page, "it is off", f"() => !{_ON}")
        stopped = "Conversation stopped · voice is off · Not sent."
        assert await page.evaluate(_BUBBLE) == stopped
        await page.wait_for_timeout(4500)
        assert await page.evaluate(_BUBBLE) == stopped and len(line.lines) == 4
        assert await page.evaluate(_LIVE) == 0
        await page.locator(".session-detail-head").click(position={"x": 2, "y": 2})
        assert await page.evaluate(_BUBBLE) is None

        # A page left from an earlier deck chat is told so, and not asked for again.
        await button.click()
        await wait_until(page, "it listens", _LISTENING)
        line.send({"type": "fallback", "reason": "not the deck chat", "text": ""})
        await wait_until(page, "it is off", f"() => !{_ON}")
        assert "no longer the deck chat" in await page.evaluate(_BUBBLE)

        # A browser that cannot run it says so.
        await page.evaluate("window.AudioWorkletNode = undefined")
        await button.click()
        assert "can’t run" in await page.evaluate(_BUBBLE)
        assert not await page.evaluate(f"{on} || {_ON}")
        await page.locator("form.inject-form textarea[name=message]").fill("typed")
        await browser.close()
