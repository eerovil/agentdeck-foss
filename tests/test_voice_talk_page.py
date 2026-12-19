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


async def test_voice_mode_takes_over_by_the_switch_on_a_fallback_and_in_another_chat(tmp_path):
    """The two never run together: the 🎤 menu's "Conversation" swaps them and is kept on
    the device; a fallback, or another chat opened, goes on in voice mode."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    live = "() => __streams.filter((s) => s.active).length"
    async with _live_server(_deck_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser, page, _host = await _voice_page(playwright, base_url)
        line = _Line(page)
        await line.install()
        await page.goto(f"{base_url}/sessions/codex:test:sid")
        button = page.locator("form.inject-form [data-voice-button]")
        mic = page.locator("form.inject-form [data-voice-mic]")
        switch = page.locator("form.inject-form [data-voice-talk]")
        on = "() => AgentDeckVoiceTalk.on()"
        voice_mode = f"() => {_ON} && !AgentDeckVoiceTalk.on()"
        await button.click()
        await wait_until(page, "it listens", _LISTENING)

        await _hold(page, mic)
        assert await switch.get_attribute("aria-checked") == "true"
        await switch.click()
        await wait_until(page, "voice mode runs", voice_mode)
        await wait_until(page, "with one microphone", f"() => ({live})() === 1")
        assert await switch.get_attribute("aria-checked") == "false"
        await page.reload()
        await wait_until(page, "voice mode still", voice_mode)
        # The app's shortcut then opens voice mode too, also when it was off.
        await button.click()
        await wait_until(page, "it is off", f"() => !{_ON}")
        await page.goto(f"{base_url}/sessions/codex:test:sid?voice=on")
        await wait_until(page, "voice mode by the shortcut", voice_mode)
        await _hold(page, mic)
        await switch.click()
        await wait_until(page, "the conversation runs", on)
        await wait_until(page, "it listens", _LISTENING)
        assert await page.evaluate(live) == 1

        line.send(
            {
                "type": "fallback",
                "reason": "speech",
                "text": "Back to voice mode.",
                "wav": base64.b64encode(_silent_wav()).decode(),
            }
        )
        await wait_until(page, "voice mode runs", voice_mode)

        # Words that cannot be spoken are shown a while first: they may say "not sent".
        await page.evaluate("agentdeckVoiceMode.off()")
        await button.click()
        await wait_until(page, "it listens", _LISTENING)
        line.send({"type": "fallback", "reason": "speech", "text": "Not sent.", "wav": ""})
        await wait_until(page, "it is shown", f"() => {_BUBBLE} === 'Not sent.'")
        await page.wait_for_timeout(1500)
        assert await page.evaluate(on) and await page.evaluate(_BUBBLE) == "Not sent."
        await wait_until(page, "voice mode runs", voice_mode)

        # A jump to another chat, made once what is being read has been heard.
        await page.evaluate("agentdeckVoiceMode.off()")
        await button.click()
        await wait_until(page, "it listens", _LISTENING)
        jump = """(n) => { const slot = document.getElementById('chat-jump-slot');
            slot.innerHTML = '<span data-chat-jump=\\'{"id": "j' + n + '",'
              + ' "path": "/sessions/codex:test:other", "title": "Other"}\\'></span>';
            slot.dispatchEvent(new CustomEvent('htmx:sseMessage', {bubbles: true})); }"""
        # With "Stay on deck chat" it opens over the deck chat, and the talk goes on.
        await page.evaluate("localStorage.setItem('agentdeck:deck-voice-hold', '1')")
        await page.evaluate(jump, 1)
        await page.locator("[data-deck-voice-frame] iframe").wait_for()
        assert await page.evaluate(on)
        await page.locator("[data-deck-voice-close]").click()
        await page.evaluate("localStorage.removeItem('agentdeck:deck-voice-hold')")
        await page.evaluate(jump, 2)
        await page.wait_for_url("**/sessions/codex:test:other", timeout=15000)
        await wait_until(page, "voice mode goes on there", voice_mode)
        assert line.told[-1] == {"type": "end"}
        await browser.close()
