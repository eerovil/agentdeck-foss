"""The new voice's page (`voice.js`, #6440) in a browser, on the real route: a stand-in
microphone makes the sound, and the speech service's models are stand-ins."""

import base64
import contextlib
import json

import pytest
from test_composer_speech import _FAKE_MICROPHONE, _host_voice_app, _silent_wav, _until, _voice_page
from test_voice import voice_deck  # noqa: F401 - a fixture

pytest.importorskip("playwright")
pytestmark = pytest.mark.browser

STATE = "document.querySelector('[data-voice-live]').dataset.voiceState || ''"


async def test_a_talk_by_phone_from_the_tap_to_the_end(voice_deck, tmp_path, monkeypatch):  # noqa: F811
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    from agentdeck.voice import ear, talk

    monkeypatch.setattr(ear, "QUIET_S", 1.5)
    monkeypatch.setattr(talk, "NUDGE_S", 0.5)
    app, server = voice_deck
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        context = await browser.new_context(
            service_workers="block", viewport={"width": 360, "height": 780}
        )
        await context.add_init_script(_FAKE_MICROPHONE)
        page = await context.new_page()
        broken = []
        page.on("pageerror", lambda error: broken.append(str(error)))

        async def state(wanted):
            await wait_until(page, wanted, f"() => ({STATE}) === '{wanted}'")

        async def lines(count):
            await wait_until(
                page,
                f"{count} lines",
                f"() => document.querySelectorAll('[data-voice-said] li').length === {count}",
            )
            return await page.locator("[data-voice-said] li").all_text_contents()

        async def sound(ms):
            await page.evaluate("__mic.level(0.5)")
            await page.wait_for_timeout(ms)
            await page.evaluate("__mic.level(0)")

        await page.goto(f"{base_url}/voice")
        await page.locator("[data-voice-start]").click()
        assert await lines(1) == ["Moikka!"]
        await state("listening")
        assert (await page.evaluate("__asked"))[0]["echoCancellation"] is True

        server.line_s = 8  # a long answer, talked over
        await sound(600)
        assert (await lines(4))[1:] == ["hei maailma", "Kuulin sen.", "Kerronko lisää?"]
        await state("speaking")
        server.line_s = 0.2
        await sound(900)
        assert (await lines(7))[-3:] == ["hei maailma", "Kuulin sen.", "Kerronko lisää?"]

        await state("resting")
        assert "Hey Jarvis" in await page.locator("[data-voice-status]").text_content()
        await page.locator("[data-voice-mute]").click()  # a tap wakes it
        await state("listening")

        await page.reload()  # the page comes back to the same talk
        await wait_until(page, "back on", f"() => ['listening', 'resting'].includes({STATE})")
        assert await page.locator("[data-voice-said] li").count() == 0  # and greets no more

        await page.locator("[data-voice-start]").click()
        await state("")
        assert await page.locator("[data-voice-status]").text_content() == "Tap 🎧 to talk"
        assert broken == []
        await browser.close()


async def test_the_page_comes_back_after_a_lost_line_and_starts_a_fallen_talk_once(voice_deck):  # noqa: F811
    from conftest import async_playwright, wait_until
    from test_inject import _live_server

    app, _server = voice_deck
    lines, sounds = [], []

    def opened(line):
        lines.append(line)
        line.on_message(lambda message: sounds.append(message) if type(message) is bytes else None)
        line.send(json.dumps({"type": "started", "id": f"talk-{len(lines)}"}))
        line.send(json.dumps({"type": "listening"}))

    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            args=["--autoplay-policy=no-user-gesture-required"]
        )
        page = await browser.new_page(service_workers="block")
        await page.add_init_script(_FAKE_MICROPHONE)
        await page.route_web_socket("**/api/voice/live*", opened)

        async def shows(text):
            find = "(text) => document.querySelector('main').textContent.includes(text)"
            await wait_until(page, text, find, arg=text)

        await page.goto(f"{base_url}/voice")
        await page.locator("[data-voice-start]").click()
        await shows("Listening")
        lines[-1].send(json.dumps({"type": "status", "text": "other_voice"}))
        await shows("That was not your voice")
        for n, text in ((3, "Aha"), (3, "Aha, hyvä juttu."), (9, "Ei mitään")):
            lines[-1].send(json.dumps({"type": "you", "n": n, "text": text}))
        await shows("Ei mitään")  # a new matter is not written over the one before it
        written = await page.locator("[data-voice-said] li").all_text_contents()
        assert written == ["Aha, hyvä juttu.", "Ei mitään"]

        lines[-1].send(json.dumps({"type": "resting", "beep": True}))
        await shows("Hey Jarvis")
        await page.wait_for_timeout(1500)  # what was being said as it began to rest goes on
        before = len(sounds)
        await page.wait_for_timeout(500)
        assert len(sounds) == before  # a quiet room stays on the phone
        await page.evaluate("__mic.rumble(0.3, 0.5, 9000)")
        await page.wait_for_timeout(4700)  # 3 s to learn it as the room, and what follows a sound
        before = len(sounds)
        await page.wait_for_timeout(700)
        assert len(sounds) == before  # so does a car's rumble (#4249), louder than a voice
        await page.evaluate("__mic.pulse(0.5, 400)")
        await page.wait_for_timeout(500)
        assert len(sounds) > before + 20  # with the sound before it, for its name

        await lines[-1].close()
        await shows("Connection lost · trying again")
        await shows("Listening")
        assert "resume=talk-1" in lines[1].url and "again" not in lines[1].url

        fallen = {"type": "fallback", "reason": "speech", "text": "Keskustelu katkesi.", "wav": ""}
        await page.evaluate(
            "() => { window.speechSynthesis.speak = (own) => { setTimeout(own.onend, 50); }; }"
        )
        lines[-1].send(json.dumps(fallen))
        await shows("Keskustelu katkesi.")
        await shows("Listening")
        assert len(lines) == 3 and "again=1" in lines[2].url
        lines[-1].send(json.dumps(fallen))  # within the same minute
        await shows("Voice stopped · Keskustelu katkesi.")
        assert len(lines) == 3
        assert await page.locator("[data-voice-start]").get_attribute("aria-pressed") == "false"

        await page.locator("[data-voice-start]").click()  # and then another phone takes it
        await shows("Listening")
        lines[-1].send(json.dumps({"type": "ended", "reason": "taken", "text": ""}))
        await shows("Voice moved to another phone")
        await page.wait_for_timeout(2000)
        assert len(lines) == 4  # it does not take it back
        await browser.close()


# --- in the chats

DECK, OTHER = "/sessions/codex:test:sid", "/sessions/codex:test:other"
SHOWN = "document.querySelector('.voice-control .speech-status').textContent"
LIVE = "() => __streams.filter((s) => s.active).length"


class _Line:
    """The server's end of `/api/voice/live`: every line the page opened, what it sent."""

    def __init__(self, page):
        self.page, self.lines, self.urls, self.told = page, [], [], []
        self.loud, self.sounds = False, 0

    def _opened(self, line):
        self.lines.append(line)
        self.urls.append(line.url)
        line.on_message(self._heard)
        self.send({"type": "started", "id": "talk-1"})
        self.send({"type": "listening"})

    def _heard(self, message):
        if isinstance(message, str):
            self.told.append(json.loads(message))
        else:
            self.loud = any(message)
            self.sounds += 1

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


@contextlib.asynccontextmanager
async def _chats(tmp_path, agent_suffix=""):
    """The deck chat and another chat, and the server's end of a talk's line."""
    from conftest import async_playwright
    from test_inject import _live_server

    app = _deck_app(tmp_path)
    async with _live_server(app) as base_url, async_playwright() as playwright:
        browser, page, host = await _voice_page(playwright, base_url, agent_suffix=agent_suffix)
        broken = []
        page.on("pageerror", lambda error: broken.append(str(error)))
        line = _Line(page)
        await page.route_web_socket("**/api/voice/live*", line._opened)
        yield base_url, page, host, line
        assert broken == []
        await browser.close()


async def _shows(page, text):
    from conftest import wait_until

    await wait_until(page, text, f"(text) => {SHOWN}.includes(text)", arg=text)


async def _off(page):
    from conftest import wait_until

    await wait_until(
        page, "voice off", "() => !document.documentElement.classList.contains('voice-on')"
    )


async def _until_told(page, line, kind, count=1):
    await _until(page, kind, lambda: [t["type"] for t in line.told].count(kind) >= count)


async def _hold(page, button):
    box = await button.bounding_box()
    await page.mouse.move(box["x"] + 5, box["y"] + 5)
    await page.mouse.down()
    await page.wait_for_timeout(700)
    await page.mouse.up()


async def test_the_deck_chat_starts_mutes_and_ends_a_talk(tmp_path):
    async with _chats(tmp_path) as (base_url, page, _host, line):
        await page.goto(base_url + DECK)
        ear, mic = page.locator("[data-voice-start]"), page.locator("form [data-voice-mute]")
        pocket, menu = page.locator("[data-pocket-button]"), page.locator("[data-voice-menu]")
        assert not await pocket.is_visible()
        for start in (ear, mic):
            await start.click()
            await _shows(page, "Listening")
            assert await page.evaluate(LIVE) == 1 and await pocket.is_visible()
            await ear.click()
            await _off(page)
            await _until_told(page, line, "end")
            assert line.told[-1] == {"type": "end", "tapped": True}  # not so when it ends itself
            assert await page.evaluate(LIVE) == 0
        await page.goto(f"{base_url}{DECK}?voice=on")
        await _shows(page, "Listening")
        assert "voice=on" not in page.url
        await mic.click()
        await _shows(page, "Microphone off")
        assert await page.evaluate(LIVE) == 0 and not await page.evaluate(
            "document.querySelector('form [data-voice-mute]').hasAttribute('data-voice-hears')"
        )
        await page.reload()  # the same talk, and the microphone stays off
        await _shows(page, "Microphone off")
        assert "resume=talk-1" in line.urls[-1] and await page.evaluate(LIVE) == 0
        await mic.click()
        await _shows(page, "Listening")
        await _until_told(page, line, "listen")

        await _hold(page, mic)
        assert await menu.is_visible()
        for shown in (menu, page.locator("[data-voice-status]")):  # whole on a phone
            box = await shown.bounding_box()
            assert box["x"] >= 0 and box["x"] + box["width"] <= 360
        items = await menu.locator("button").all_text_contents()
        assert items == ["Stay on deck chat", "Interrupt by talking"]
        await page.locator("[data-voice-over]").click()
        await _until_told(page, line, "interrupts", 2)
        assert line.told[-1] == {"type": "interrupts", "on": False}
        assert await page.locator("[data-voice-over]").get_attribute("aria-checked") == "false"
        await page.mouse.click(5, 300)
        assert not await menu.is_visible()
        await _shows(page, "Listening")  # holding 🎤 did not turn it off

        # Pocket mode, and a new version's reload, wait for the talk and the black screen.
        held = "AgentDeckVoiceHoldsReload()"
        assert await page.evaluate(held)
        await pocket.click()
        assert await page.locator("[data-pocket-screen]").is_visible()
        line.send({"type": "ended", "reason": "stopped", "text": ""})
        await _off(page)
        assert await page.evaluate(held)
        await page.evaluate("document.documentElement.classList.remove('pocket-on')")
        assert not await page.evaluate(held)


async def test_a_talk_ends_when_another_chat_takes_the_deck_chats_place(tmp_path):
    from conftest import wait_until

    going = f"AgentDeckVoiceJump({{}}, () => AgentDeckSessionNavigation.open('{OTHER}'))"
    async with _chats(tmp_path) as (base_url, page, _host, line):
        await page.goto(base_url + DECK)
        ear = page.locator("[data-voice-start]")
        await ear.click()
        await _shows(page, "Listening")

        # The box turned to the side chat: 🎤 is dictation there.
        side = """(mode) => { agentdeckSidePanel.mode = () => mode; document.dispatchEvent(
            new CustomEvent('agentdeck:side-mode', {detail: {mode}})); }"""
        await page.evaluate(side, "side")
        await _off(page)
        count = len(line.lines)
        await page.locator("form [data-voice-mute]").click()
        await wait_until(page, "it dictates", LIVE + " === 1")
        assert len(line.lines) == count
        await page.locator("form [data-voice-mute]").click()
        await wait_until(page, "dictation ends", "() => !__streams.some((s) => s.active)")
        await page.evaluate(side, "main")

        # "Stay on deck chat": the other chat opens over it, and the talk goes on.
        await ear.click()
        await _shows(page, "Listening")
        await page.evaluate("localStorage.setItem('agentdeck:deck-voice-hold', '1')")
        assert await page.evaluate(f"AgentDeckDeckVoiceHold.take('{OTHER}')")
        frame = page.locator("[data-deck-voice-frame]")
        await frame.wait_for()
        assert await frame.locator("[data-deck-voice-here]").text_content() == "Open in full"
        await wait_until(
            page,
            "it listens on",
            "() => document.querySelector('[data-deck-voice-who]').textContent.includes('listens')",
        )
        await page.locator("[data-deck-voice-close]").click()
        await page.evaluate("localStorage.removeItem('agentdeck:deck-voice-hold')")
        await _shows(page, "Listening")

        # Asked to open a chat, it goes once the reply has been read, and the talk ends.
        line.say(1, "Avaan sen.", seconds=2)
        await _shows(page, "Avaan sen.")  # what it says stands by 🎧
        assert await page.evaluate(going)
        await page.wait_for_timeout(1500)
        assert page.url.endswith(DECK)
        await page.wait_for_url("**" + OTHER, timeout=15000)
        await _until_told(page, line, "played")
        await _off(page)
        assert line.told[-1] == {"type": "end"} and await page.evaluate(LIVE) == 0
        assert await page.locator("[data-voice-start]").count() == 0
        count = len(line.lines)
        await page.goto(base_url + DECK)
        await page.wait_for_timeout(500)
        assert len(line.lines) == count  # it does not start again by itself


async def test_the_talk_goes_on_under_the_pages_opened_over_the_deck_chat(tmp_path):
    """With "Stay on deck chat" (#4959), links and Back work in the frame, not on the talk."""
    from conftest import wait_until

    who = "(text) => document.querySelector('[data-deck-voice-who]').textContent.includes(text)"
    at = "(path) => document.querySelector('[data-deck-voice-frame] iframe').contentWindow"
    at += ".location.pathname === path"
    async with _chats(tmp_path) as (base_url, page, _host, line):
        await page.goto(base_url + DECK)
        ear, layer = page.locator("[data-voice-start]"), page.locator("[data-deck-voice-frame]")
        await ear.click()
        await _shows(page, "Listening")
        await _hold(page, page.locator("form [data-voice-mute]"))
        await page.locator("form [data-deck-voice-hold]").click()
        await page.evaluate("document.querySelector('.session-detail').kept = true")

        async def goes_on():
            await _shows(page, "Listening")
            assert page.url.endswith(DECK) and len(line.lines) == 1
            assert await page.evaluate("document.querySelector('.session-detail').kept")
            sounds = line.sounds
            await _until(page, "the sound goes on", lambda: line.sounds > sounds + 5)

        await page.locator("a.back").click()  # a link of the deck chat's own page
        await wait_until(page, "the front page", at, arg="/")
        assert not await layer.locator("[data-deck-voice-here]").is_visible()  # it is no chat
        await page.evaluate(f"AgentDeckDeckVoiceHold.take('{OTHER}')")
        await wait_until(page, "the other chat", at, arg=OTHER)
        await layer.locator("[data-deck-voice-here]").wait_for()
        framed = page.frames[1]
        await wait_until(
            framed,
            "one microphone",
            "() => document.documentElement.classList.contains('voice-held-above') &&"
            " ![...document.querySelectorAll('[data-speech-button], [data-voice-start]')]"
            ".some((button) => button.offsetParent)",
        )
        await page.evaluate("document.querySelector('form [data-voice-mute]').click()")
        await wait_until(page, "it does not claim to listen", who, arg="🎤 off")
        await page.evaluate("document.querySelector('form [data-voice-mute]').click()")
        await wait_until(page, "it listens", who, arg="Deck chat listens")
        await layer.locator("[data-deck-voice-front]").click()
        await wait_until(page, "the front page in the frame", at, arg="/")
        await goes_on()
        for step in (page.go_back, page.go_forward, page.go_back):
            await step()
            await layer.wait_for(state="detached")
            await page.wait_for_timeout(200)
            await goes_on()

        await page.evaluate(f"AgentDeckDeckVoiceHold.take('{OTHER}')")
        await wait_until(page, "the other chat", at, arg=OTHER)
        await layer.locator("[data-deck-voice-here]").click()
        await page.wait_for_url("**" + OTHER)
        await _off(page)
        assert line.told[-1] == {"type": "end"} and await layer.count() == 0


async def test_elsewhere_the_microphone_only_writes_into_the_box(tmp_path):
    from conftest import wait_until

    async with _chats(tmp_path) as (base_url, page, host, line):
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.url.endswith("/inject") else None)
        await page.goto(f"{base_url}{OTHER}?voice=on")
        assert await page.locator("[data-voice-start]").count() == 0
        mic = page.locator("form.inject-form [data-speech-button]")
        assert await mic.get_attribute("title") == "Dictate"
        await mic.click()
        await wait_until(page, "it listens", "() => __streams.some((s) => s.active)")
        await host.hear("korjaa se zoomi")
        await wait_until(
            page,
            "the words",
            "() => document.querySelector('form.inject-form textarea')"
            ".value === 'Korjaa se zoomi.'",
        )
        await page.wait_for_timeout(1500)
        assert sent == [] and line.lines == [] and host.said == []


APP = """([allowed, seq]) => document.dispatchEvent(new CustomEvent(
    'agentdeck-app-background-voice', {detail: {allowed, seq}}))"""
PRESS = """(call) => document.dispatchEvent(new CustomEvent(
    'agentdeck-app-press', {detail: {call}}))"""


async def test_the_app_is_answered_and_its_headset_presses_are_told(tmp_path):
    async with _chats(tmp_path, " AgentDeckApp/1.0") as (base_url, page, _host, line):
        logs = []
        page.on("console", lambda m: logs.append((m.text, m.location["url"].split("?")[0])))

        def logged(text):
            return [where for said, where in logs if said == text]

        await page.add_init_script(
            "window.__tones = 0; const start = OscillatorNode.prototype.start;"
            "OscillatorNode.prototype.start = function (...a) {"
            " window.__tones += 1; return start.apply(this, a); };"
        )
        await page.goto(base_url + DECK)
        (ready,) = logged("agentdeck-app-voice-ready")
        assert ready.endswith("/voice_mode.js")
        await page.locator("[data-voice-start]").click()
        await _shows(page, "no headphones")  # nothing starts before the app has answered
        assert not line.lines and await page.evaluate("__streams.length") == 0
        assert await page.evaluate("__tones") == 0  # nor any sound, though nobody hears this one
        await page.evaluate(APP, [True, 7])
        await _shows(page, "Listening")
        assert len(logged("agentdeck-app-ack:7")) == 1 and logged("agentdeck-app-presses:1")

        await page.evaluate(APP, [False, 8])  # in the background, the headphones off
        await _shows(page, "no headphones")
        assert await page.evaluate(LIVE) == 0 and logged("agentdeck-app-ack:8")
        sounds = line.sounds
        await page.evaluate(PRESS, False)
        await page.wait_for_timeout(300)
        assert line.sounds == sounds and await page.evaluate(LIVE) == 0
        await page.evaluate(APP, [True, 9])
        await _shows(page, "Listening")
        assert "resume=talk-1" in line.urls[-1]
        await page.reload()  # the talk that goes on after a reload waits for the answer too
        await _shows(page, "no headphones")
        assert await page.evaluate("[__tones, __streams.length]") == [0, 0]
        await page.evaluate(APP, [False, 10])
        assert await page.evaluate("__tones") == 1  # the page stays awake to hear the next one
        await page.evaluate(APP, [True, 11])
        await _shows(page, "Listening")

        await page.evaluate(PRESS, False)
        await _until_told(page, line, "press")
        line.send({"type": "awake", "beep": True})
        await page.locator("form [data-voice-mute]").click()
        await _shows(page, "Microphone off")
        await page.evaluate(PRESS, True)  # the call link dropped, and not by a press here
        await page.wait_for_timeout(300)
        assert await page.evaluate(LIVE) == 0
        await page.evaluate(PRESS, False)
        await _shows(page, "Listening")
        await _until_told(page, line, "press", 2)
        line.send({"type": "awake", "beep": True})
        await page.evaluate(PRESS, True)  # and here it is one
        await _until_told(page, line, "press", 3)
        line.send({"type": "awake", "beep": True})
        await page.wait_for_timeout(200)

        await line.lines[-1].close()
        await _shows(page, "Connection lost")
        await page.evaluate(PRESS, False)
        await _until_told(page, line, "press", 4)  # once the line is back

        await page.locator("[data-voice-start]").click()
        await _off(page)
        assert logged("agentdeck-app-presses:0")


LATER = "(ms) => { const now = Date.now; Date.now = () => now() + ms; }"


async def test_a_talk_left_alone_over_a_minute_waits_for_a_tap(tmp_path):
    """The phone opened the deck chat, and a call from 17 minutes before went on (#6541)."""
    async with _chats(tmp_path, " AgentDeckApp/1.0") as (base_url, page, _host, line):

        async def nothing_starts(lines):
            await page.wait_for_timeout(500)
            assert len(line.lines) == lines and await page.evaluate(LIVE) == 0

        await page.goto(base_url + DECK)
        await page.evaluate(APP, [True, 1])
        await page.locator("[data-voice-start]").click()
        await _shows(page, "Listening")

        # Paused by the app: a short one goes on by itself, a long one after a tap.
        await page.evaluate(APP, [False, 2])
        await page.evaluate(LATER, 50_000)
        await page.evaluate(APP, [True, 3])
        await _shows(page, "Listening")
        await page.evaluate(APP, [False, 4])
        await page.evaluate(LATER, 70_000)
        await page.evaluate(APP, [True, 5])
        await _shows(page, "tap 🎧 to go on")
        await page.evaluate(APP, [False, 6])  # and it is no younger for a second pause
        await page.evaluate(APP, [True, 7])
        await _shows(page, "tap 🎧 to go on")
        await nothing_starts(2)
        await page.locator("[data-voice-start]").click()
        await _shows(page, "Listening")
        assert len(line.lines) == 3 and "resume=talk-1" in line.urls[-1]

        # A page that slept with its line open.
        await page.evaluate(LATER, 90_000)
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        await _shows(page, "tap 🎧 to go on")
        await nothing_starts(3)
        await page.locator("[data-voice-start]").click()
        await _shows(page, "Listening")

        # One that slept while the line was lost.
        await line.lines[-1].close()
        await _shows(page, "trying again")
        await page.evaluate(LATER, 70_000)
        await _shows(page, "Connection lost · voice is off")
        await _off(page)
        await nothing_starts(4)


@pytest.mark.parametrize("paused", [True, False])
async def test_a_talk_left_alone_over_a_minute_is_over_on_the_next_page(tmp_path, paused):
    async with _chats(tmp_path, " AgentDeckApp/1.0") as (base_url, page, _host, line):
        await page.goto(base_url + DECK)
        await page.evaluate(APP, [True, 1])
        await page.locator("[data-voice-start]").click()
        await _shows(page, "Listening")
        if paused:
            await page.evaluate(APP, [False, 2])
        # The page's own clock goes on, and the next page's is the real one.
        await page.evaluate(
            "(ms) => { const now = Date.now; const set = Storage.prototype.setItem;"
            " Date.now = () => now() + ms;"
            " Storage.prototype.setItem = function (key, value) {"
            "  if (key === 'agentdeck.voice') {"
            "   const kept = JSON.parse(value); kept.at -= ms; value = JSON.stringify(kept); }"
            "  return set.call(this, key, value); }; }",
            1_020_000,
        )
        await page.reload()
        await page.evaluate(APP, [True, 3])
        await page.wait_for_timeout(700)
        assert len(line.lines) == 1 and await page.evaluate("__streams.length") == 0
        await _off(page)


async def test_the_minute_of_a_paused_talk_goes_on_over_a_reload(tmp_path):
    async with _chats(tmp_path, " AgentDeckApp/1.0") as (base_url, page, _host, line):
        await page.goto(base_url + DECK)
        await page.evaluate(APP, [True, 1])
        await page.locator("[data-voice-start]").click()
        await _shows(page, "Listening")
        await page.evaluate(APP, [False, 2])
        await page.reload()
        await _shows(page, "no headphones")
        await page.evaluate(LATER, 50_000)
        await page.evaluate(  # allowed again, and the line does not come
            "() => { window.__real = WebSocket; window.WebSocket = class {"
            " constructor() { this.readyState = 0; setTimeout(() => this.onclose(), 50); }"
            " close() {} }; }"
        )
        await page.evaluate(APP, [True, 3])
        await _shows(page, "trying again")
        await page.evaluate(APP, [False, 4])
        await page.evaluate("() => { window.WebSocket = window.__real; }")
        await page.evaluate(LATER, 15_000)
        await page.evaluate(APP, [True, 5])
        await _shows(page, "tap 🎧 to go on")
        assert len(line.lines) == 1 and await page.evaluate(LIVE) == 0
        await page.locator("[data-voice-start]").click()
        await _shows(page, "Listening")
        assert "resume=talk-1" in line.urls[-1]


@pytest.mark.parametrize("tapped", [False, True])
async def test_a_talk_whose_sound_the_browser_held_back_is_not_started_late(tmp_path, tapped):
    async with _chats(tmp_path) as (base_url, page, _host, line):
        await page.add_init_script(
            "if (sessionStorage.getItem('held')) {"
            " const own = AudioContext.prototype, resume = own.resume;"
            " const state = Object.getOwnPropertyDescriptor(BaseAudioContext.prototype, 'state');"
            " const waiting = []; window.__held = true;"
            " Object.defineProperty(own, 'state', {get() {"
            "  return window.__held ? 'suspended' : state.get.call(this); }});"
            " own.resume = function () { return window.__held"
            "  ? new Promise((done) => waiting.push(done)) : resume.call(this); };"
            " window.__allow = () => { window.__held = false; waiting.forEach((done) => done()); };"
            "}"
        )
        await page.goto(base_url + DECK)
        await page.locator("[data-voice-start]").click()
        await _shows(page, "Listening")
        await page.evaluate("sessionStorage.setItem('held', '1')")
        await page.reload()
        await _shows(page, "tap 🎧 to go on")
        await page.evaluate(LATER, 1_020_000)
        if not tapped:
            await page.evaluate("__allow()")
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            await page.wait_for_timeout(700)
            await _shows(page, "tap 🎧 to go on")
            assert len(line.lines) == 1 and await page.evaluate("__streams.length") == 0
        await page.locator("[data-voice-start]").click()
        if tapped:
            await page.evaluate("__allow()")
        await _shows(page, "Listening")
        assert len(line.lines) == 2 and "resume=talk-1" in line.urls[-1]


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


async def test_pocket_mode_blacks_the_screen_and_ignores_touches_while_the_talk_goes_on(tmp_path):
    """#4792: taps under the black screen, Back and a short slide do nothing; a slide all the
    way leaves it with the talk still on."""
    from conftest import wait_until

    async with _chats(tmp_path) as (base_url, page, _host, line):
        await page.goto(base_url + DECK)
        ear, pocket = page.locator("[data-voice-start]"), page.locator("[data-pocket-button]")
        hint = page.locator("[data-pocket-hint]")
        await ear.click()
        await _shows(page, "Listening")
        await pocket.click()
        assert await page.evaluate(_POCKET) and await hint.is_hidden()
        assert await page.evaluate(
            "getComputedStyle(document.querySelector('[data-pocket-screen]')).backgroundColor"
        ) == "rgb(0, 0, 0)"
        url, box = page.url, await ear.bounding_box()
        await page.mouse.click(box["x"] + 5, box["y"] + 5)
        assert await ear.get_attribute("aria-pressed") == "true"
        assert "voice still on" in await hint.inner_text()
        await page.evaluate("history.back()")
        await page.wait_for_timeout(300)
        await _slide(page, 0.5)
        assert await page.evaluate(_POCKET) and page.url == url
        sounds = line.sounds
        await page.wait_for_timeout(500)
        assert line.sounds > sounds  # it listens on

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
        await page.evaluate("document.documentElement.classList.remove('voice-on')")
        await page.mouse.click(5, 300)
        assert "voice is off" in await hint.inner_text()
        await page.evaluate("document.documentElement.classList.add('voice-on')")

        await _slide(page, 1.0)
        assert not await page.evaluate(_POCKET)
        # Its own history entry goes with it, the chat's own left as it was.
        await wait_until(
            page,
            "back on the chat's entry",
            "() => !history.state.agentdeckPocket"
            " && history.state.agentdeckMobileLayer === 'chat'",
        )
        assert page.url == url and await ear.get_attribute("aria-pressed") == "true"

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
        await page.mouse.click(5, 300)
        await _slide(page, 1.0)
        assert not await page.evaluate(_POCKET)
        await page.evaluate("window.__grant()")
        await wait_until(page, "fullscreen left", "() => window.__exits === 1")


_SERVICE_WORKER_ASKED = """
  window.__updates = 0;
  Object.defineProperty(navigator.serviceWorker, 'controller', {
    configurable: true, get: () => ({scriptURL: '/sw.js'})
  });
  navigator.serviceWorker.register = () => Promise.resolve({
    update: () => { window.__updates += 1; return Promise.resolve(); }
  });
"""


async def test_an_open_page_asks_for_a_deploy_and_the_talk_holds_its_reload(tmp_path):
    """A page left open asks for a new service worker when shown again and when a live stream
    opens again (#4645); its reload waits until the talk is over."""
    from conftest import wait_until

    async with _chats(tmp_path) as (base_url, page, _host, _line):
        await page.add_init_script(_SERVICE_WORKER_ASKED)
        await page.goto(base_url + DECK)
        await wait_until(page, "the load's check", "() => window.__updates > 0")
        for event in ("new Event('visibilitychange')", "new CustomEvent('htmx:sseOpen')"):
            await page.wait_for_timeout(2100)
            before = await page.evaluate("window.__updates")
            await page.evaluate(f"document.dispatchEvent({event})")
            assert await page.evaluate("window.__updates") == before + 1
            # Several streams opening together ask once.
            await page.evaluate("document.dispatchEvent(new CustomEvent('htmx:sseOpen'))")
            assert await page.evaluate("window.__updates") == before + 1

        ear = page.locator("[data-voice-start]")
        await ear.click()
        await _shows(page, "Listening")
        await page.evaluate(
            "window.__old = true;"
            " navigator.serviceWorker.dispatchEvent(new Event('controllerchange'))"
        )
        await page.wait_for_timeout(1000)
        assert await page.evaluate("window.__old")
        await ear.click()
        await wait_until(page, "reloaded", "() => !window.__old", timeout=15000)
