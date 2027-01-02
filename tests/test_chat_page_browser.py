"""The rewritten chat page in a browser (#6735), on a phone's screen unless said otherwise. The
names p1–p12 are those of the issue's "Acceptance v1"."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from conftest import async_playwright
from test_chat_page import (  # noqa: F401 -- ``page`` and ``codex_log`` are fixtures
    COMPACTION,
    A,
    B,
    codex_log,
    codex_message,
    handed,
    line,
    page,
)
from test_core import deck  # noqa: F401 -- a fixture
from test_web import _live_server

from agentdeck.db import ChatNote

pytestmark = [pytest.mark.browser, pytest.mark.asyncio]
PHONE = {"width": 390, "height": 780}
MESSAGES = "**/sessions/*/messages"
PATH = f"/sessions/{A}"
BOX, BUBBLES = "#inject-message", ".chat-bubble"
END = "(() => { const d = document.querySelector('.session-detail');"
END += " return Math.round(d.scrollHeight - d.clientHeight - d.scrollTop); })()"


@asynccontextmanager
async def _opened(app, path: str = PATH, viewport=PHONE, **also):
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport=viewport, service_workers="block", has_touch=True, **also
        )
        tab = await context.new_page()
        tab.problems = []
        tab.on("pageerror", lambda error: tab.problems.append(str(error)))
        await tab.goto(base + path)
        await tab.wait_for_selector(".session-detail[data-chat-ready]")
        try:
            yield tab
            assert tab.problems == []
        finally:
            await context.close()


async def _introduced(tab) -> None:
    """The deck knows what the page shows."""
    async with tab.expect_response(
        lambda answer: answer.url.endswith("/story") and answer.status == 204
    ):
        await tab.evaluate("htmx.reconnectSSE(document.body, true)")


async def _shot(tab, name: str) -> None:
    if folder := os.environ.get("CHAT_PAGE_SHOTS"):
        await tab.screenshot(path=str(Path(folder) / f"{name}.png"))


async def _words(tab, selector: str = BUBBLES) -> list[str]:
    return [text.strip() for text in await tab.locator(selector).all_inner_texts()]


async def test_p5_the_message_is_on_the_page_once_all_the_way(page):  # noqa: F811
    """A bubble at once, its states, then the line in its place in one step."""
    core = page.deck
    async with _opened(page.app) as tab:
        await tab.evaluate(
            """() => {
              window.counts = [];
              const look = () => window.counts.push(
                [...document.querySelectorAll('.transcript-stage .ev-text')]
                  .filter((node) => node.textContent.trim() === 'hello there').length);
              new MutationObserver(look).observe(document.querySelector('.transcript-stage'),
                {childList: true, subtree: true, characterData: true});
            }"""
        )
        await tab.fill(BOX, "hello there")
        await tab.press(BOX, "Enter")
        assert await tab.input_value(BOX) == ""
        await tab.locator(BUBBLES, has_text="On its way").wait_for()
        await _shot(tab, "on-its-way")
        await asyncio.to_thread(core.start)
        await tab.locator(".transcript .ev.user", has_text="hello there").wait_for()
        assert await tab.locator(BUBBLES).count() == 0
        counts = await tab.evaluate("window.counts")
        assert set(counts[counts.index(1) :]) == {1}, "twice, or gone for a while"
        assert await tab.evaluate(END) <= 1
        await _shot(tab, "read")
        await tab.reload()
        await tab.locator(".transcript .ev.user", has_text="hello there").wait_for()
        assert await tab.locator(BUBBLES).count() == 0
    assert core.got() == ["hello there"]


async def test_p6_a_hanging_first_request_never_gives_two_messages(page):  # noqa: F811
    """It hangs in front of the deck, the repeat gets a 502, the page is loaded again, and then
    the first one lands."""
    core = page.deck
    async with _opened(page.app) as tab:
        await _introduced(tab)
        held, tries = [], []
        first, repeated = asyncio.Event(), asyncio.Event()

        async def answer(route):
            tries.append(route.request.post_data_json["id"])
            if len(tries) == 1:
                held.append(route.request.post_data)
                first.set()
                return  # never answered
            await route.fulfill(status=502, body="Bad gateway")
            repeated.set()

        await tab.route(MESSAGES, answer)
        await tab.clock.install()
        await tab.fill(BOX, "only once")
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="Sending").wait_for()
        # The optimistic bubble appears before the storage lock and the request timer.
        await asyncio.wait_for(first.wait(), 5)
        await tab.clock.run_for(11_000)
        await asyncio.wait_for(repeated.wait(), 5)
        await tab.clock.run_for(25_000)
        await tab.locator(BUBBLES, has_text="Did not leave").wait_for(timeout=4000)
        await _shot(tab, "closed")
        sent = len(tries)
        assert len(set(tries)) == 1, "a repeat has the same id"
        await tab.reload()
        await tab.locator(BUBBLES, has_text="Did not leave").wait_for()
        assert len(tries) == sent, "a page that was loaded again only asks"
        assert await tab.input_value(BOX) == ""
        await tab.unroute(MESSAGES)
        landed = await tab.request.post(
            tab.url.split("/sessions/")[0] + PATH + "/messages",
            data=held[0], headers={"content-type": "application/json"},
        )  # fmt: skip
        assert landed.status == 422
        await tab.get_by_role("button", name="Back to the box").click()
        await tab.locator(BUBBLES).wait_for(state="detached", timeout=3000)
        assert await tab.input_value(BOX) == "only once"
        assert await tab.locator(BUBBLES).count() == 0
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="On its way").wait_for()
        await asyncio.to_thread(core.start)
        await tab.locator(".transcript .ev.user", has_text="only once").wait_for()
    assert core.got() == ["only once"]


async def test_p7_a_lost_answer_is_asked_about(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await _introduced(tab)

        async def lost(route):
            await route.fetch()
            await route.abort()

        await tab.route(MESSAGES, lost)
        await tab.fill(BOX, "saved but not told")
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="On its way").wait_for()
        assert await tab.locator(BUBBLES).count() == 1
        assert await tab.evaluate(
            "Object.keys(localStorage).filter(k => k.startsWith('agentdeck-chat:'))"
            ".every(k => Object.keys(JSON.parse(localStorage[k]).presses).length === 0)"
        )
    assert len(page.deck.door.open_sends(page.deck.name)) == 1


async def test_p8_refused_words_come_back_and_a_secret_is_not_kept(page, monkeypatch):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.fill(BOX, "Stuck?")
        await tab.press(BOX, "Enter")
        await tab.locator("[data-chat-says]:visible").wait_for()
        assert await tab.input_value(BOX) == "Stuck?" and await tab.locator(BUBBLES).count() == 0
        # Something else is in the box by then: the words stay at their bubble, with a way back.
        go = asyncio.Event()

        async def slow(route):
            await go.wait()
            await route.continue_()

        await tab.route(MESSAGES, slow)
        await tab.press(BOX, "Enter")
        await tab.fill(BOX, "another thought")
        go.set()
        await tab.get_by_role("button", name="Move to the box").click()
        await tab.locator(BUBBLES).wait_for(state="detached", timeout=3000)
        assert await tab.input_value(BOX) == "another thought\n\nStuck?"
        assert await tab.locator(BUBBLES).count() == 0
        await tab.unroute(MESSAGES)

        from agentdeck.session_secrets import SecretRuntimeError

        async def offline(*args, **kwargs):
            raise SecretRuntimeError()

        monkeypatch.setattr("agentdeck.web.chat.sending.issue_runtime_secret", offline)
        await tab.fill(BOX, "look\n/secret NAME hunter2")
        await tab.press(BOX, "Enter")
        await tab.locator("[data-chat-says]", has_text="Nothing was sent").wait_for(timeout=3000)
        assert "Nothing was sent" in await tab.locator("[data-chat-says]").inner_text()
        assert await tab.locator(BUBBLES).count() == 0
        assert "hunter2" not in await tab.evaluate("JSON.stringify(localStorage)")
        assert "look" in await tab.evaluate("JSON.stringify(localStorage)")
    assert page.deck.door.open_sends(page.deck.name) == []


async def test_p8_two_tabs_with_the_same_words_send_them_once(page):  # noqa: F811
    async with _opened(page.app) as one:
        await one.fill(BOX, "the same words")
        two = await one.context.new_page()
        # A tab that sleeps hears nothing of the other's press.
        await two.add_init_script(
            "window.addEventListener('storage', e => e.stopImmediatePropagation(), true)"
        )
        await two.goto(one.url)
        assert await two.input_value(BOX) == "the same words"
        await two.focus(BOX)
        await one.press(BOX, "Enter")
        await one.locator(BUBBLES, has_text="On its way").wait_for()
        await two.press(BOX, "Enter")
        await two.locator("[data-chat-says]", has_text="another tab").wait_for()
        assert await two.input_value(BOX) == ""
        # What is written after that is a new message.
        await two.fill(BOX, "and more")
        await two.press(BOX, "Enter")
        await one.locator(BUBBLES, has_text="and more").wait_for()
    rows = page.deck.door.open_sends(page.deck.name)
    assert [row.text for row in rows] == ["the same words", "and more"]


async def test_p8_a_browser_that_keeps_nothing_still_sends(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.evaluate(
            "() => { Storage.prototype.setItem = () => { throw new Error('full') } }"
        )
        await tab.locator(BOX).press_sequentially("hi")
        await tab.locator("[data-chat-says]:visible").wait_for(timeout=3000)
        assert "keeps nothing" in await tab.locator("[data-chat-says]").inner_text()
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="On its way").wait_for()


@pytest.mark.parametrize("side", [False, True])
async def test_p2_p4_the_reader_keeps_the_place(page, monkeypatch, side):  # noqa: F811
    """Higher up nothing moves the lines being read: not new lines, not earlier ones, not the
    keyboard. At the end the newest line stays in view."""
    if side:
        from agentdeck.web.chat import starts

        controls = starts.controls

        def started(*args):
            return controls(*args) | {"is_side": True, "main_key": B}

        monkeypatch.setattr(starts, "controls", started)
    page.write(*(line(f"line {n}\n\nmore of it") for n in range(900)))
    top = """(() => {
      const head = document.querySelector('.session-detail-head').getBoundingClientRect().bottom;
      const seen = [...document.querySelectorAll('.transcript > [data-block]')]
        .find((node) => node.getBoundingClientRect().bottom > head);
      return [seen.dataset.block, Math.round(seen.getBoundingClientRect().top)];
    })()"""
    async with _opened(page.app) as tab:
        await _introduced(tab)
        assert await tab.locator(".side-view-head").is_visible() == side
        assert await tab.evaluate(END) <= 1
        page.write(line("the newest"))
        await tab.locator(".transcript", has_text="the newest").wait_for()
        assert await tab.evaluate(END) <= 1
        await tab.set_viewport_size({"width": 390, "height": 420})  # the keyboard
        await tab.wait_for_function(f"{END} <= 1")
        await tab.set_viewport_size(PHONE)
        await tab.wait_for_function(f"{END} <= 1")

        # Also when the page's size changes at the very moment of the scroll.
        await tab.evaluate("""() => {
          document.querySelector('.transcript-stage').style.paddingBottom = '300px';
          document.querySelector('.session-detail').scrollTop = 3000;
        }""")
        await tab.wait_for_timeout(100)
        place = await tab.evaluate(top)
        page.write(line("one more"))
        await tab.locator(".transcript", has_text="one more").wait_for()
        await tab.set_viewport_size({"width": 390, "height": 420})
        await tab.wait_for_timeout(100)
        assert await tab.evaluate(top) == place
        await tab.set_viewport_size(PHONE)

        await tab.evaluate("document.querySelector('.session-detail').scrollTop = 0")
        await tab.wait_for_timeout(100)
        block, at = await tab.evaluate(top)
        count = await tab.locator(".transcript > [data-block]").count()
        await tab.get_by_role("button", name="Load earlier").click()
        await tab.wait_for_function(
            f"document.querySelectorAll('.transcript > [data-block]').length > {count}"
        )
        await tab.wait_for_timeout(100)
        moved = await tab.evaluate(
            f"document.querySelector('[data-block=\"{block}\"]').getBoundingClientRect().top"
        )
        assert abs(moved - at) <= 2
        # One's own message is followed.
        await tab.fill(BOX, "mine")
        await tab.press(BOX, "Enter")
        await tab.wait_for_function(f"{END} <= 1")


async def test_s2_a_codex_messages_name_comes_without_moving_the_reader(page, codex_log):  # noqa: F811
    """Codex writes who a message is from on the line after it, which may come later."""
    for id, sender in (("mine", "person"), ("theirs", "agent:x"), ("last", "person")):
        await asyncio.to_thread(handed, page.deck, id, sender)
    codex_log(*(part for n in range(30) for part in codex_message(f"old {n}", None)))
    unknown = ".transcript .ev-from:text-is('Sender not known')"
    async with _opened(page.app, f"/sessions/{page.at}") as tab:
        await _introduced(tab)
        before = await tab.locator(unknown).count()
        for id in ("mine", "theirs"):
            said, done = codex_message(id, f"g-{id}")
            codex_log(said)
            await tab.locator(".transcript .ev.user", has_text=id).wait_for()
            await _shot(tab, f"codex-{id}-before")
            codex_log(done)
            line_ = tab.locator(".transcript .ev.user", has_text=id)
            await line_.locator(".ev-role:not(:text-is('Sender not known'))").wait_for(
                state="attached"
            )
            await _shot(tab, f"codex-{id}")
            assert await tab.evaluate(END) <= 1
        assert await tab.locator(unknown).count() == before
        said, done = codex_message("last", "g-last")
        codex_log(said)
        await tab.locator(".transcript .ev.user", has_text="last").wait_for()
        await tab.evaluate("document.querySelector('.session-detail').scrollTop = 700")
        await tab.wait_for_timeout(100)
        top = "document.querySelectorAll('.transcript > [data-block]')[12]"
        top += ".getBoundingClientRect().top"
        place = await tab.evaluate(top)
        codex_log(done)
        await tab.wait_for_function(
            "n => [...document.querySelectorAll('.transcript .ev-from')]"
            ".filter((node) => node.textContent === 'Sender not known').length === n",
            arg=before,
            timeout=8000,
        )
        assert await tab.evaluate(top) == place


async def test_p1_what_the_reader_opened_stays_open(page):  # noqa: F811
    """A tool's row redrawn in place, with the kept scripts that group them at work."""
    tool = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls\necho"}}
    page.write(line("before"), line("x", message={"content": [tool]}), line("after"))
    async with _opened(page.app) as tab:
        await _introduced(tab)
        row = tab.locator(".transcript details.tool-call").first
        await row.evaluate("node => { node.open = true }")
        text = page.log().read_text()
        page.log().write_text(text.replace("echo", "echo changed"))
        page.write(line("and on"))
        await tab.locator(".transcript", has_text="and on").wait_for()
        assert await row.evaluate("node => node.open")
        texts = await _words(tab, ".transcript .ev.assistant .ev-text")
        assert texts == ["before", "after", "and on"]


# Draws nothing. A shorter line in its place makes the deck read the log from the start again.
NOT_YET = {"type": "not-yet", "room": "x" * 2000}


def _step(id: str, command: str, **also) -> dict:
    tool = {"type": "tool_use", "id": id, "name": "Bash", "input": {"command": command}}
    return line(id, message={"content": [tool]}, **also)


async def test_a_step_above_joined_steps_stays(page):  # noqa: F811
    """#7069: the "▸ 2 steps" line is there before the reader reads the page."""
    page.write(line("go", "user"), NOT_YET, _step("a", "echo a"), _step("b", "echo b"))
    async with _opened(page.app) as tab:
        await _introduced(tab)
        steps = tab.locator(".transcript .tool-call")
        assert await steps.count() == 2
        text = page.log().read_text()
        for command in ("echo first", "echo z"):
            added = json.dumps(_step("z", command))
            page.log().write_text(text.replace(json.dumps(NOT_YET), added))
            await steps.first.filter(has_text=command).wait_for(timeout=8000)
            assert await steps.count() == 3
            assert await tab.locator(".tool-block-summary").count() == 1


async def test_a_changed_line_stays_above_its_note_and_steps(page):  # noqa: F811
    """#7069: what other scripts put below a line keeps its place, and is as the reader left it."""
    at, later = "2026-12-28T07:45:00Z", {"timestamp": "2026-12-28T07:50:00Z"}
    steps = _step("a", "echo a", **later), _step("b", "echo b", **later)
    page.write(line("first words"), *steps, line("done", **later))
    page.app.state.control_db.save_chat_note(
        ChatNote("o/r", 901, page.chat, 3, False, "helper", "u", "A note.", None, at, at)
    )
    async with _opened(page.app) as tab:
        await _introduced(tab)
        below = tab.locator(".transcript > .chat-note + .tool-block-summary")
        await below.click()
        note = tab.locator(".transcript > .chat-note")
        await note.evaluate("node => { node.open = false }")
        # A shorter log is read from the start again.
        page.log().write_text(page.log().read_text().replace("first words", "short"))
        changed = tab.locator(".transcript .ev.assistant .ev-text").first
        await changed.filter(has_text="short").wait_for(timeout=8000)
        assert "short" in await note.evaluate("node => node.previousElementSibling.textContent")
        assert not await note.evaluate("node => node.open")
        assert await below.get_attribute("aria-expanded") == "true"


async def test_p11_back_after_a_notification_shows_the_list(page):  # noqa: F811
    """Nobody has touched the page. The app asks it, and it steps to the list by itself."""
    async with _opened(page.app) as tab:
        await tab.wait_for_function("history.state && history.state.agentdeckDepth > 0")
        assert await tab.evaluate("agentDeckBack()") is True
        await tab.wait_for_function(
            "location.pathname === '/' || document.body.classList.contains('mobile-list-open')"
        )
        assert await tab.evaluate("window.agentDeckBack ? agentDeckBack() : false") is False


@pytest.mark.parametrize("touched", (False, True))
async def test_p11_a_browsers_back_is_the_pages_also_after_a_touch(page, touched):  # noqa: F811
    """A phone's Back asks the CloseWatcher to close. Escape does too, and stays in the chat."""
    async with _opened(page.app) as tab:
        await tab.add_init_script(
            """const Real = window.CloseWatcher;
            window.CloseWatcher = class extends Real {
              constructor() { super(); window.lastWatcher = this; } };"""
        )
        await tab.reload()
        await tab.wait_for_function("history.state && history.state.agentdeckDepth > 0")
        if touched:
            await tab.locator(".session-detail-head").tap(position={"x": 20, "y": 5})
        menu = tab.locator("details[data-chat-menu]")
        for opened in (False, True, False):
            if opened:
                await menu.locator("summary").click()
            await tab.keyboard.press("Escape")
            await tab.wait_for_timeout(100)
            assert await menu.get_attribute("open") is None
            assert await tab.locator(".chat-page").is_visible()
        # Back closes the open menu first, and only then the chat.
        await menu.locator("summary").click()
        await tab.evaluate("lastWatcher.requestClose()")
        await tab.wait_for_function("!document.querySelector('[data-chat-menu]').open")
        assert await tab.locator(".chat-page").is_visible()
        await tab.wait_for_timeout(50)
        await tab.evaluate("lastWatcher.requestClose()")
        await tab.wait_for_function(
            "location.pathname === '/' || document.body.classList.contains('mobile-list-open')"
        )


async def test_p11_back_closes_a_panel_first(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.evaluate(
            """() => { const p = document.createElement('div'); p.popover = 'auto';
              p.textContent = 'panel'; document.body.append(p); p.showPopover(); }"""
        )
        assert await tab.evaluate("agentDeckBack()") is True
        assert await tab.evaluate("document.querySelector(':popover-open')") is None
        assert await tab.locator(".chat-page").is_visible()


async def test_p12_the_page_goes_on_after_the_web_program_restarts(page):  # noqa: F811
    """The program that knew what this page shows is gone; the next one is told again."""
    async with _opened(page.app) as tab:
        await _introduced(tab)
        page.app.state.chat_pages.watches._open.clear()
        page.write(line("meanwhile"))
        await _introduced(tab)
        await tab.locator(".transcript", has_text="meanwhile").wait_for()
        blocks = await tab.evaluate(
            "[...document.querySelectorAll('.transcript > [data-block]')].map(n => n.dataset.block)"
        )
        assert len(blocks) == len(set(blocks))


@pytest.mark.parametrize("viewport", (PHONE, {"width": 1400, "height": 900}))
async def test_p8_a_chat_opened_from_another_page_works(page, viewport):  # noqa: F811
    async with _opened(page.app, viewport=viewport) as tab:
        await tab.goto(tab.url.removesuffix(PATH) + "/")
        assert await tab.locator(".chat-page").count() == 0
        await tab.evaluate(f"AgentDeckSessionNavigation.open({PATH!r})")
        await tab.locator(".chat-page[data-chat-ready]").wait_for()
        await _introduced(tab)
        await tab.fill(BOX, "after another page")
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="On its way").wait_for()
        page.write(line("and a new line"))
        await tab.locator(".transcript", has_text="and a new line").wait_for()
    assert [row.text for row in page.deck.door.open_sends(page.chat)] == ["after another page"]


async def test_a_desktop_opens_the_page_in_place_from_the_list(page):  # noqa: F811
    async with _opened(page.app, viewport={"width": 1400, "height": 900}) as tab:
        await _introduced(tab)
        await tab.fill(BOX, "from a desktop")
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="On its way").wait_for()
        await _shot(tab, "desktop")


async def test_w2_import_once_and_keep_a_later_edit(page):  # noqa: F811
    async with _opened(page.app) as tab:
        key = f"agentdeck:message-draft:{PATH}/inject"
        await tab.evaluate("key => sessionStorage.setItem(key, 'from yesterday')", key)
        await tab.reload()
        assert await tab.input_value(BOX) == "from yesterday"
        await tab.evaluate("""async () => {
          const chat = document.querySelector('[data-chat]').dataset.chat;
          const other = AgentDeckChat.Shelf(chat, () => {});
          await navigator.locks.request('agentdeck-chat:' + chat, () => {
            document.querySelector('[data-chat-box]').requestSubmit();
            other.draft('the next thought');
          });
        }""")
        await tab.locator(BUBBLES, has_text="from yesterday").wait_for(timeout=3000)
        await tab.reload()
        assert await tab.input_value(BOX) == "the next thought"
        await tab.fill(BOX, "")
        await tab.reload()
        assert await tab.input_value(BOX) == ""


async def test_w3_append_command_and_phrase(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.fill(BOX, "/comp")
        command = tab.locator(".composer-suggestion", has_text="/compact")
        assert await command.count() == 1
        await command.click()
        await tab.locator("[data-chat-box]").evaluate(
            """form => form.dispatchEvent(new CustomEvent("chat:add", {detail:{text:"more"}}))"""
        )
        await tab.click("[data-chat-menu] summary")
        await tab.click("[data-chat-phrase='Status check']")
        assert await tab.input_value(BOX) == "/compact\n\nmore\n\nStatus check"
        assert not page.deck.door.open_sends(page.deck.name)
        await tab.fill(BOX, "")
        await tab.click("[data-chat-menu] summary")
        await tab.click("[data-chat-phrase='Status check']")
        await tab.locator(BUBBLES, has_text="Status check").wait_for()
        assert await tab.input_value(BOX) == ""


@pytest.mark.parametrize("age,edited", [(9999, False), (10000, False), (10001, False), (1, True)])
async def test_w3_early_press(page, age, edited):  # noqa: F811
    async with _opened(page.app) as tab:

        async def hold(route):
            await tab.fill(BOX, "early")
            await tab.evaluate(
                """age => {
              const real = Date.now;
              Date.now = () => 100000;
              const form = document.querySelector('[data-chat-box]');
              form.requestSubmit();
              form.requestSubmit();
              Date.now = () => 100000 + age;
              window.restoreTime = () => Date.now = real;
            }""",
                age,
            )
            if edited:
                await tab.fill(BOX, "later")
            await route.continue_()

        await tab.route("**/chat/page.js?*", hold)
        await tab.reload()
        await tab.evaluate("restoreTime()")
        if age < 10000 and not edited:
            assert await tab.input_value(BOX) == ""
            await tab.locator(BUBBLES, has_text="early").wait_for(timeout=3000)
        else:
            assert "press again" in (await tab.inner_text("[data-chat-says]")).lower()
            assert await tab.input_value(BOX) == ("later" if edited else "early")
            assert not page.deck.door.open_sends(page.deck.name)


async def test_w2_corrupt_storage_is_not_erased(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.evaluate("""() => {
          const key = 'agentdeck-chat:' + document.querySelector('[data-chat]').dataset.chat;
          localStorage.setItem(key, 'damaged');
        }""")
        await tab.reload()
        await tab.fill(BOX, "still here")
        assert "keeps nothing" in await tab.locator("[data-chat-says]").inner_text()
        assert "damaged" in await tab.evaluate("JSON.stringify(localStorage)")


async def test_w4_joined_short_messages_fit(page):  # noqa: F811
    page.write(line("one\n\ntwo", "user"))
    async with _opened(page.app) as tab:
        body = tab.locator(".ev.user .ev-message-body").last
        assert await body.evaluate("n => n.scrollHeight <= n.clientHeight + 1")


async def test_w5_choose_reload_and_send_file_only(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.set_input_files(
            "[data-chat-upload]",
            dict(name="read.txt", mimeType="text/plain", buffer=b"hello"),
            timeout=2000,
        )
        await tab.get_by_label("Remove read.txt").wait_for(timeout=3000)
        await tab.reload()
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="read.txt").wait_for(timeout=3000)
        await tab.locator(BUBBLES, has_text="On its way").wait_for(timeout=3000)
    assert len(page.deck.door.open_sends(page.chat)) == 1


async def test_w6_a_secret_does_not_repeat(page):  # noqa: F811
    async with _opened(page.app) as tab:
        sent = []

        async def lost(route):
            sent.append(route.request.post_data_json)
            await route.fulfill(status=502)

        await tab.route("**/secret", lost)
        await tab.fill(BOX, "safe\n/secret TEST unsafe")
        await tab.press(BOX, "Enter")
        await tab.locator(BUBBLES, has_text="Not known").wait_for(timeout=2000)
        assert len(sent) == 1
        assert "unsafe" not in await tab.evaluate(
            "JSON.stringify(localStorage) + document.body.innerText"
        )
        await tab.reload()
        assert len(sent) == 1


async def test_w5_pasting_a_file(page):  # noqa: F811
    async with _opened(page.app) as tab:
        assert not tab.problems
        await tab.locator(BOX).evaluate("""input => {
          const data = new DataTransfer();
          data.items.add(new File(['hello'], 'pasted.txt'));
          input.dispatchEvent(new ClipboardEvent('paste', {clipboardData:data}));
        }""")
        assert not tab.problems
        await tab.get_by_label("Remove pasted.txt").wait_for(timeout=2000)
        await tab.fill(BOX, "see here")
        async with tab.expect_response("**/messages", timeout=2500) as response:
            await tab.press(BOX, "Enter")
            assert not tab.problems
        answer = await response.value
        assert answer.ok, await answer.text()


async def test_w7_continue_from_the_box(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.fill(BOX, "move these words")
        await tab.click(".chat-more-open")
        await tab.get_by_role("button", name="Continue in new chat").click(timeout=2000)
        await tab.locator(".chat-bubble a").wait_for(timeout=4000)
        token = await tab.locator(".chat-bubble").get_attribute("data-send-id")
        assert page.pages.chats.start(token).source == B
        await tab.reload()
        await tab.locator(".chat-bubble a").wait_for(timeout=4000)
        assert len(page.pages.chats.chat(page.chat).starts) == 1


async def test_w8_deck_box_uses_the_same_sender(page):  # noqa: F811
    async with _opened(page.app) as tab:
        await tab.goto(tab.url.split("/sessions/")[0] + "/meta")
        await tab.fill("[data-chat-box] textarea", "first words")
        await tab.press("[data-chat-box] textarea", "Enter")
        await tab.locator(".chat-bubble a").wait_for(timeout=4000)
        assert len(page.app.state.db.deck_chat_starts()) == 1
        await _shot(tab, "deck-first")


async def test_w5_upload_completion_cannot_replace_another_tabs_words(page):  # noqa: F811
    async with _opened(page.app) as tab:
        waiting = asyncio.Event()
        finish = asyncio.Event()

        async def hold(route):
            waiting.set()
            await finish.wait()
            await route.fulfill(status=200, json={})

        await tab.route("**/uploads/*", hold)
        await tab.fill(BOX, "here")
        await tab.set_input_files(
            "[data-chat-upload]", dict(name="read.txt", mimeType="text/plain", buffer=b"hello")
        )
        await asyncio.wait_for(waiting.wait(), 3)
        await tab.evaluate("""async () => {
          window.key = document.querySelector('[data-chat-box]').dataset.shelf;
          window.other = AgentDeckChat.Shelf(key, () => {});
          other.draft('newer words', []);
        }""")
        finish.set()
        await tab.get_by_label("Remove read.txt").wait_for(timeout=3000)
        kept = await tab.evaluate("""async () => {
            await navigator.locks.request('agentdeck-chat:' + key, () => {});
            return other.read();
        }""")
        assert kept["draft"] == "newer words" and not kept["files"]
        assert await tab.input_value(BOX) == "here"


async def test_q10_changed_question_keeps_old_words_separate(page, monkeypatch):  # noqa: F811
    from dataclasses import replace

    from test_chat_questions import BOX as question
    from test_chat_questions import CHOICE

    from agentdeck.providers import PROVIDERS

    current = [question]
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: current[0])
    async with _opened(page.app) as tab:
        await _introduced(tab)
        field = tab.locator(".chat-question input[type=text]")
        await field.fill("A different red")
        await tab.wait_for_function("""() => {
            const chat = document.querySelector('.chat-page');
            return AgentDeckChat.AnswerShelf.list(chat.dataset.chat).some(
                row => row.fields[0]?.[1] === 'A different red');
        }""")
        await _shot(tab, "question")
        await tab.reload()
        await tab.wait_for_function(
            "document.querySelector('.chat-question input[type=text]')?.value === 'A different red'"
        )
        current[0] = replace(question, questions=(replace(CHOICE, options=()),))
        await tab.wait_for_selector("[data-closed-answers] button", timeout=5000)
        assert not await field.input_value()
        assert "A different red" in await tab.inner_text("[data-closed-answers]")
        await _shot(tab, "changed")
        current[0] = replace(question, questions=(replace(CHOICE, secret=True, options=()),))
        await tab.locator(".chat-question input[type=password]").fill("private-example")
        await tab.route("**/answers", lambda route: route.abort())
        await tab.click(".chat-question [data-give=accept]")
        await tab.locator("[data-outcome]", has_text="Not known").wait_for()
        assert await tab.input_value(".chat-question input[type=password]") == "private-example"
        assert "private-example" not in await tab.evaluate(
            "JSON.stringify([localStorage,sessionStorage])"
        )
        await tab.evaluate("""() => {
            const chat = document.querySelector('.chat-page');
            AgentDeckChat.questions(chat, {unknown:true, status:"Away", "worker-exit":"Stopped"});
            AgentDeckChat.questions(chat, {unknown:false});
        }""")
        assert await tab.text_content('[data-panel="status"]') == "Away"
        assert await tab.inner_text('[data-panel="worker-exit"]') == "Stopped"
        assert "Not known" in await tab.inner_text("[data-outcome]")
        assert await tab.input_value(".chat-question input[type=password]") == "private-example"
        await _shot(tab, "lost-private")
        await tab.reload()
        assert not await tab.input_value(".chat-question input[type=password]")
        await tab.click(".chat-more-open")
        await _shot(tab, "details")


@pytest.mark.parametrize("pick_first", [True, False])
async def test_a_choice_and_its_details_go_together(page, monkeypatch, pick_first):  # noqa: F811
    """#7027: neither clears the other, through a redraw and a reload."""
    from dataclasses import replace

    from playwright.async_api import expect
    from test_chat_questions import BOX as question
    from test_chat_questions import CHOICE

    from agentdeck.models import Capability, InteractionOption
    from agentdeck.providers import PROVIDERS

    options = (InteractionOption("Red"), InteractionOption("Blue"))
    first = replace(CHOICE, options=options)
    free = replace(CHOICE, id="q2", prompt="Anything else?", options=())
    current = [replace(question, questions=(first, free), dismissible=True)]
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: current[0])
    session = page.state.sessions[A]
    page.state.sessions[A] = replace(
        session, capabilities=session.capabilities | {Capability.INTERACT}
    )
    async with _opened(page.app) as tab:
        await _introduced(tab)
        pick, text = tab.locator('[name="pick:q1"]').first, tab.locator('[name="text:q1"]')
        await expect(text).to_have_attribute("placeholder", "Add details or type your own answer…")
        await expect(tab.locator('[name="text:q2"]')).to_have_attribute(
            "placeholder", "Type your answer…"
        )
        await _shot(tab, "details-hint")
        steps = [pick.check, lambda: text.fill("but darker")]
        for step in steps if pick_first else reversed(steps):
            await step()

        async def both():
            await expect(pick).to_be_checked()
            await expect(text).to_have_value("but darker")

        await both()
        await _shot(tab, "details-given")
        current[0] = replace(current[0], id="remaining", questions=(first,))
        await tab.locator('[name="text:q2"]').wait_for(state="detached", timeout=5000)
        await both()
        await tab.reload()
        await both()
        async with tab.expect_response("**/answers") as reply:
            await tab.click(".chat-question button[type=submit]")
        assert (await reply.value).status == 200
        (press,) = page.app.state.control_db.pending_forms()
        assert page.pages.door.send_of(press).asked["answers"] == {"q1": ["Red", "but darker"]}


async def test_q11_epic_and_child_race_on_restart(page, monkeypatch):  # noqa: F811
    """Two devices. The app, claims, runner restart and provider handover are real.
    The fixture supplies the epic relationship and the CLI that asks the question."""
    import json
    from dataclasses import replace

    from test_core import until

    from agentdeck import chat_owners, step_questions
    from agentdeck.models import Capability
    from agentdeck.providers import PROVIDERS
    from agentdeck.providers.claude_code.provider import _pending_from_dict
    from agentdeck.web.chat import questions

    core = page.deck
    folder = core.folder / "c1"
    (folder / "ask").touch()
    await asyncio.to_thread(core.start)
    await asyncio.to_thread(core.send, "ask", chat=page.chat)
    await asyncio.to_thread(until, lambda: core.door.chat(page.chat).question)
    box = _pending_from_dict(json.loads(core.door.chat(page.chat).question))
    await asyncio.to_thread(core.stop)
    session = page.state.sessions[A]
    page.state.sessions[A] = replace(
        session, capabilities=session.capabilities | {Capability.INTERACT}
    )
    monkeypatch.setattr(page.state, "chat_reachable_leg_key", lambda _: A)
    monkeypatch.setattr(
        page.state, "current_session_for_chat", lambda *a, **k: page.state.sessions[A]
    )
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: box)
    target = ("github_issue:o/r#2", "keeper", "github_issue:o/r#1", page.chat, A)
    monkeypatch.setattr(chat_owners, "issue_open", lambda *_: True)
    monkeypatch.setattr(chat_owners, "open_parent", lambda *_: target[0])
    monkeypatch.setattr(
        chat_owners,
        "owner_chat",
        lambda _, ref, projection=None: "keeper" if ref.number == 2 else page.chat,
    )
    monkeypatch.setattr(chat_owners, "current_leg", lambda *_: page.state.sessions[A])
    step = step_questions.StepQuestion("Step 1", "Pick a colour", "/chat", "prompt", target, box)
    monkeypatch.setattr(step_questions, "for_keeper", lambda *_: (step,))
    async with _opened(page.app, viewport={"width": 1200, "height": 820}) as epic:
        child = await epic.context.browser.new_page(viewport=PHONE)
        await child.goto(epic.url)
        await _introduced(child)
        first = epic.locator("[data-step-box] .chat-question")
        second = child.locator("#pending-interaction-slot .chat-question")
        for form in (first, second):
            await form.locator("input[type=radio]").first.check(timeout=4000)
            await form.locator("input[type=text]").first.fill("but darker")
        async with (
            epic.expect_response("**/answers") as left,
            child.expect_response("**/answers") as right,
        ):
            await asyncio.gather(
                *(
                    form.locator("[data-give=accept]").click(timeout=4000)
                    for form in (first, second)
                )
            )
        assert sorted([(await left.value).status, (await right.value).status]) == [200, 409]
        db = page.app.state.control_db
        (press,) = db.pending_forms()
        await asyncio.to_thread(core.start)
        await asyncio.to_thread(core.becomes, press, "read")
        await asyncio.to_thread(questions.settle, db, core.door)
        await child.locator(
            "#pending-interaction-slot [data-winner]", has_text="Answered:"
        ).wait_for(timeout=5000)
        await _shot(child, "winner")
        assert len((folder / "answers").read_text().splitlines()) == 1
        await child.close()


async def test_q12_lost_reply_reload_only_checks_the_press(page, monkeypatch):  # noqa: F811
    from test_chat_questions import BOX as question

    from agentdeck.providers import PROVIDERS

    current = [question]
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: current[0])
    sends = []

    async def lose(route):
        sends.append(route.request.url)
        await route.abort()

    async with _opened(page.app) as tab:
        await _introduced(tab)
        await tab.route("**/answers", lose)
        await tab.route("**/answer-status", lambda route: route.fulfill(json={"state": "waiting"}))
        await tab.fill(".chat-question input[type=text]", "Possibly sent")
        await tab.click(".chat-question [data-give=accept]")
        await tab.locator("[data-outcome]", has_text="Waiting").wait_for()
        await tab.reload()
        await tab.locator("[data-outcome]", has_text="Waiting").wait_for()
        assert await tab.is_disabled(".chat-question input[type=text]")
        assert await tab.is_disabled(".chat-question [data-give=accept]")
        current[0] = None
        await tab.locator(".chat-question").wait_for(state="detached", timeout=5000)
        assert not await tab.inner_text("[data-closed-answers]")
        assert len(sends) == 1


@pytest.mark.parametrize("by_chat", [True, False])
async def test_q1_sibling_dismissal_keeps_focus(page, monkeypatch, by_chat):  # noqa: F811
    from dataclasses import replace

    from test_chat_questions import BOX as question
    from test_chat_questions import CHOICE

    from agentdeck.models import Capability
    from agentdeck.providers import PROVIDERS

    other = replace(CHOICE, id="q2", prompt="Which shade?", multiselect=True)
    current = [replace(question, questions=(CHOICE, other), dismissible=True)]
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: current[0])
    session = page.state.sessions[A]
    page.state.sessions[A] = replace(
        session, capabilities=session.capabilities | {Capability.INTERACT}
    )
    path = f"/chats/{page.chat}" if by_chat else PATH
    async with _opened(page.app, path) as tab:
        await _introduced(tab)
        field = tab.locator('[name="text:q2"]')
        pick = tab.locator('[name="pick:q2"]')
        await pick.check(timeout=4000)
        await field.fill("Dark red")
        await field.evaluate("x => x.setSelectionRange(2, 4)")
        async with tab.expect_response("**/answers") as sent:
            await tab.locator('[data-give="dismiss:q1"]').evaluate("x => x.click()")
        assert (await sent.value).status == 200
        current[0] = replace(current[0], id="remaining", questions=(other,))
        await tab.locator('[name="text:q1"]').wait_for(state="detached", timeout=5000)
        assert await pick.is_checked()
        assert await field.input_value() == "Dark red"
        assert await field.evaluate(
            "x => [document.activeElement === x, x.selectionStart, x.selectionEnd]"
        ) == [True, 2, 4]
        assert (await tab.inner_text("body")).count("Which shade?") == 1
        await _shot(tab, "sibling")


@pytest.mark.parametrize("opened_cold", [True, False])
async def test_w5_wake_on_an_open_page(page, monkeypatch, opened_cold):  # noqa: F811
    from types import SimpleNamespace

    wake = SimpleNamespace(cost="3", stamp="current")
    cold = wake if opened_cold else None
    monkeypatch.setattr("agentdeck.web.routes_pages._cold_chat", lambda *_: cold)
    async with _opened(page.app) as tab:
        tab.set_default_timeout(4000)
        await tab.fill(BOX, "first")
        if not opened_cold:
            cold = wake
            async with tab.expect_response(MESSAGES) as refused:
                await tab.press(BOX, "Enter")
            assert (await refused.value).status == 422
            await tab.wait_for_function(
                "document.querySelector('#inject-message').value === 'first'"
            )
        await tab.press(BOX, "Enter")
        await tab.locator("[data-chat-cost]", has_text="3%").wait_for()
        await _shot(tab, "wake")
        async with tab.expect_response(MESSAGES) as first:
            await tab.click("[data-chat-wake]")
        assert (await first.value).status == 200
        cold = None
        await tab.fill(BOX, "second")
        async with tab.expect_response(MESSAGES) as second:
            await tab.press(BOX, "Enter")
        assert (await second.value).status == 200


@pytest.fixture
def forkable(monkeypatch):
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["claude_code"], "fork_refusal", lambda *_: None)


def _plus(tab, text):
    return tab.locator(".ev.assistant", has_text=text).locator("[data-chat-cut]")


@pytest.mark.parametrize(
    "viewport", [{"width": 320, "height": 640}, PHONE, {"width": 1280, "height": 800}]
)
async def test_w7_compacted_chat_opens_newer_reply_twice(page, forkable, viewport):  # noqa: F811
    page.write(
        line("Older reply"),
        line("next", "user"),
        COMPACTION,
        line("Newer reply"),
        line("end", "user"),
    )
    async with _opened(page.app, viewport=viewport) as tab:
        tab.set_default_timeout(4000)
        for _ in range(2):
            await _plus(tab, "Newer reply").wait_for()
            assert await _plus(tab, "Older reply").is_hidden()
            await _shot(tab, f"compacted-{viewport['width']}")
            button = _plus(tab, "Newer reply")
            if viewport["width"] > PHONE["width"]:
                await button.click()
            else:
                await button.tap()
            await tab.locator("[data-chat-repository]").wait_for()
            assert await tab.is_editable(BOX)
            await tab.go_back()


async def test_w7_compaction_alone_hides_old_button(page, forkable):  # noqa: F811
    page.write(line("first"), line("next", "user"))
    async with _opened(page.app) as tab:
        tab.set_default_timeout(4000)
        await _introduced(tab)
        second = await tab.context.new_page()
        await second.goto(tab.url)
        await _plus(tab, "first").wait_for()
        await _plus(second, "first").wait_for(timeout=4000)
        page.write(COMPACTION)
        await _plus(tab, "first").wait_for(state="hidden")
        await _plus(second, "first").wait_for(state="hidden", timeout=4000)
        await _introduced(tab)
        page.write(line("later"), line("end", "user"))
        await _plus(tab, "later").wait_for()
        assert await _plus(tab, "first").is_hidden()


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_w7_loaded_earlier_uses_latest_compaction_of_its_session(
    page,  # noqa: F811
    forkable,
    monkeypatch,
    rolled_back,
):
    from agentdeck.providers.claude_code import provider
    from agentdeck.transcript_rollbacks import HiddenLines

    hidden = HiddenLines()
    if rolled_back:
        hidden.add(A, 7, 8)
    monkeypatch.setattr(provider, "HIDDEN", hidden)
    page.moves(("", None, A, 0), (A, 3, B, 0), (B, 3, A, 3))
    page.write(line("independent"), line("next", "user"), session="s-c2")
    page.write(
        line("oldest"),
        line("a", "user"),
        COMPACTION,
        line("between"),
        line("b", "user"),
        COMPACTION,
    )
    page.write(line("removed"), *(line(str(i), "user") for i in range(401)))
    async with _opened(page.app) as tab:
        tab.set_default_timeout(6000)
        await tab.get_by_role("button", name="Load earlier").click()
        await _plus(tab, "independent").wait_for()
        assert await _plus(tab, "removed").count() == int(not rolled_back)
        for text in ("oldest", "between"):
            await _plus(tab, text).wait_for(state="attached")
            assert await _plus(tab, text).is_hidden()


@pytest.mark.parametrize("by_chat", [True, False])
async def test_w7_stale_link_explains_shortened_history(page, forkable, by_chat):  # noqa: F811
    page.write(line("done"), line("next", "user"), COMPACTION)
    path = f"/chats/{page.chat}" if by_chat else PATH
    async with _opened(page.app, path + f"?writing=cut&line=2&source={A}") as tab:
        warning = tab.get_by_role("alert").filter(has_text="history was shortened")
        assert await warning.is_visible()
        rect = await warning.bounding_box()
        assert 0 <= rect["y"] < rect["y"] + rect["height"] <= PHONE["height"]
        assert await tab.is_visible(BOX)
        assert not await tab.locator("[data-chat-repository]").count()
        await _shot(tab, "stale")


async def test_w7_compaction_before_submit_keeps_draft(page, forkable):  # noqa: F811
    page.write(line("done"), line("next", "user"))
    async with _opened(page.app, PATH + "?writing=cut&line=2") as tab:
        tab.set_default_timeout(4000)
        await tab.fill(BOX, "please keep this")
        page.write(COMPACTION)
        async with tab.expect_response(MESSAGES) as sent:
            await tab.locator("[data-chat-box]").dispatch_event("submit")
        assert (await sent.value).status == 422
        await tab.locator("[data-chat-says]", has_text="history was shortened").wait_for()
        assert await tab.input_value(BOX) == "please keep this"
        assert await tab.is_visible("[data-chat-repository]")


async def test_w7_cut_only_finished_replies(page, monkeypatch):  # noqa: F811
    from agentdeck.providers import PROVIDERS

    provider = PROVIDERS["claude_code"]
    monkeypatch.setattr(provider, "fork_refusal", lambda *_: None)
    page.write(line("midway"), line("finished"), line("another", "user"))
    async with _opened(page.app) as tab:
        tab.set_default_timeout(4000)
        assert (
            await tab.locator(".ev.assistant", has_text="midway")
            .locator("[data-chat-cut]")
            .is_hidden()
        )
        button = tab.locator(".ev.assistant", has_text="finished").locator("[data-chat-cut]")
        await button.wait_for()
        await _shot(tab, "cut")
        await button.click()
        await tab.locator("[data-chat-repository]").wait_for()
        await tab.go_back()
        monkeypatch.setattr(provider, "fork_choice", lambda *_: (None, None))
        await button.click()
        await tab.get_by_text("Choose a finished reply.", exact=True).wait_for()
        assert await tab.is_visible(BOX)
        monkeypatch.setattr(provider, "fork_refusal", lambda *_: "History unavailable.")
        await tab.goto(tab.url.split("?")[0] + "?writing=side")
        await tab.get_by_text("History unavailable.", exact=True).wait_for()
        assert not await tab.locator("[data-chat-cut]:visible, a[href*='writing=side']").count()


async def test_stop_ends_the_turn_shown_and_no_other(page, monkeypatch):  # noqa: F811
    """#6799, 1: the button is there while the chat works, and names what it stops."""
    from dataclasses import replace
    from unittest.mock import AsyncMock, Mock

    from agentdeck.models import Capability, InjectResult
    from agentdeck.providers import PROVIDERS
    from agentdeck.web.chat import sending

    turn, client = [f"{A}|1.5"], Mock(interrupt=AsyncMock(return_value=InjectResult(True)))
    session = page.state.sessions[A]
    page.state.sessions[A] = replace(
        session, capabilities=session.capabilities | {Capability.INTERRUPT}
    )
    monkeypatch.setattr(sending, "turn_of", lambda _: turn[0])
    async with _opened(page.app) as tab:
        monkeypatch.setattr(PROVIDERS["claude_code"], "delivery_client", lambda _: client)
        await _introduced(tab)
        stop = tab.locator("[data-chat-stop]")
        await stop.wait_for(timeout=4000)
        shown, turn[0] = turn[0], f"{A}|2.5"
        # The press reaches the deck before the page hears of the new turn.
        async with tab.expect_response("**/stop") as late:
            await stop.evaluate("(b, turn) => { b.dataset.chatStop = turn; b.click(); }", shown)
        assert (await late.value).status == 409
        await tab.get_by_text("The work has changed since. Nothing was stopped.").wait_for()
        client.interrupt.assert_not_awaited()
        turn[0] = f"{A}|3.5"
        await tab.wait_for_function(
            "document.querySelector('[data-chat-stop]').dataset.chatStop.endsWith('3.5')"
        )
        presses = []

        async def lost(route):
            presses.append(route.request.post_data_json)
            await route.abort()

        await tab.route("**/stop", lost)
        await stop.click(timeout=4000)
        await tab.get_by_text("Not known if the work stopped.").wait_for(timeout=4000)
        await _introduced(tab)  # nor does a new connection press again
        assert presses == [{"turn": turn[0]}]
        await tab.unroute("**/stop")
        client.interrupt.assert_not_awaited()
        async with tab.expect_response("**/stop") as told:
            await stop.click(timeout=4000)
        assert (await told.value).status == 200
        turn[0] = ""
        await stop.wait_for(state="hidden", timeout=4000)
    client.interrupt.assert_awaited_once_with("s-c1", turn=3.5)


@pytest.mark.parametrize("more", (False, True))
async def test_the_first_side_message_turns_to_the_side_chat(page, monkeypatch, more):  # noqa: F811
    """#6799, 3. With new words in the box the page stays, and the bubble has the link."""
    from agentdeck.providers import PROVIDERS
    from agentdeck.web.chat import sending
    from agentdeck.web.chat.page import _DOT

    fates = sending.fates

    def started(door, pressed):
        told = fates(door, pressed)
        return {
            id: fate | ({"session": B} if "starting" in fate else {}) for id, fate in told.items()
        }

    monkeypatch.setattr(sending, "fates", started)
    monkeypatch.setattr(PROVIDERS["claude_code"], "fork_refusal", lambda *_: None)
    page.write(line("finished"))
    async with _opened(page.app) as tab:
        tab.set_default_timeout(5000)
        assert await tab.locator(".side-switch a").count() == 2
        # The mark of a new side reply has no text: its style is all there is to see.
        await tab.evaluate(
            "dot => { document.querySelector('[sse-swap=side_reply]').innerHTML = dot; }", _DOT
        )
        mark = tab.locator(".side-switch-dot")
        assert (await mark.bounding_box())["width"] == 7
        if shots := os.environ.get("AGENTDECK_SCREENSHOT_DIR"):
            await tab.locator(".chat-writer").screenshot(path=f"{shots}/side-dot.png")
        await tab.click("[data-side-mode=side]")
        await tab.locator(".chat-writer.side-mode").wait_for()
        await tab.wait_for_selector(".session-detail[data-chat-ready]")
        if more:
            held = asyncio.Event()

            async def hold(route):
                await held.wait()
                await route.continue_()

            await tab.route("**/messages", hold)
        await tab.fill(BOX, "a side thought")
        await tab.press(BOX, "Enter")
        if more:
            await tab.fill(BOX, "one thing more")
            held.set()
            await tab.locator(".chat-bubble a").wait_for()
            assert "writing=side" in tab.url and await tab.input_value(BOX) == "one thing more"
        else:
            await tab.wait_for_url(lambda url: "writing=side" not in url)
            assert PATH not in tab.url


async def test_one_submit_answers_all_the_questions(page, monkeypatch):  # noqa: F811
    """#6799, 9: one press for both, and the one left empty stays open."""
    from dataclasses import replace

    from test_chat_questions import BOX as question
    from test_chat_questions import CHOICE

    from agentdeck.models import Capability
    from agentdeck.providers import PROVIDERS

    asked = tuple(replace(CHOICE, id=f"q{n}", prompt=f"Which {n}?") for n in (1, 2, 3))
    box = replace(question, questions=asked, dismissible=True)
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: box)
    session = page.state.sessions[A]
    page.state.sessions[A] = replace(
        session, capabilities=session.capabilities | {Capability.INTERACT}
    )
    posts = []
    async with _opened(page.app) as tab:
        tab.on("request", lambda r: posts.append(r) if r.url.endswith("/answers") else None)
        submit = tab.locator(".chat-question button[type=submit]")
        assert await submit.count() == 1
        colours = """([a, b]) => getComputedStyle(document.querySelector(a)).backgroundColor ===
          getComputedStyle(document.querySelector(b)).backgroundColor"""
        assert await tab.evaluate(colours, [".chat-question button[type=submit]", ".chat-send"])
        await tab.check('[name="pick:q1"]')
        await tab.fill('[name="text:q2"]', "Blue")
        async with tab.expect_response("**/answers") as reply:
            await submit.click()
        told = await (await reply.value).json()
        assert sorted(told["given"]) == ["q1", "q2"]
        assert await tab.is_enabled('[name="text:q3"]')
        assert await tab.is_disabled('[name="text:q2"]')
    assert len(posts) == 1


async def test_a_desktop_keeps_the_usage_bars_and_opens_an_extra_pane(page):  # noqa: F811
    """#6799, 5 and 8."""
    async with _opened(page.app, viewport={"width": 1400, "height": 900}) as tab:
        bars = tab.locator("#limit-bars")
        assert await bars.locator(".usage-mini").count() == 1
        await bars.evaluate("e => e.replaceChildren()")  # what the page missed while away
        await _introduced(tab)
        await bars.locator(".usage-mini").wait_for(state="attached", timeout=4000)
        await tab.click("[data-session-extra-add]")
        pane = tab.frame_locator("iframe[src*='pane=extra']")
        await pane.locator(".chat-page[data-chat-ready]").wait_for(timeout=8000)
        assert await pane.locator("[data-session-extra-add]:visible, .session-sidebar").count() == 0
        for move in ("[data-side-mode=side]", ".side-view-back"):
            async with tab.expect_event("framenavigated"):
                await pane.locator(move).click(timeout=4000)
            await pane.locator(".chat-page[data-chat-ready]").wait_for(timeout=8000)
            (frame,) = tab.frames[1:]
            assert "pane=extra" in frame.url and ("writing=side" in frame.url) == ("mode" in move)
            assert await pane.locator(".topbar:visible, .session-sidebar").count() == 0


@pytest.mark.parametrize("closed", [False, True])
async def test_a_lost_joint_submit_is_not_known_until_the_deck_tells(page, monkeypatch, closed):  # noqa: F811
    """#6812: "never seen" says nothing of what was left out; a saved press does."""
    from dataclasses import replace

    from playwright.async_api import expect
    from test_chat_questions import BOX as question
    from test_chat_questions import CHOICE

    from agentdeck.providers import PROVIDERS

    asked = tuple(replace(CHOICE, id=f"q{n}", prompt=f"Which {n}?") for n in (1, 2))
    current = [replace(question, questions=asked, dismissible=True)]
    monkeypatch.setattr(PROVIDERS["claude_code"], "pending_interaction", lambda *_: current[0])
    told, checks = {"state": "never seen", "given": None}, []

    async def status(route):
        checks.append(route.request.post_data)
        await route.fulfill(json=told)

    async with _opened(page.app) as tab:
        tab.set_default_timeout(5000)
        await _introduced(tab)
        await tab.route("**/answers", lambda route: route.abort())
        await tab.route("**/answer-status", status)
        for n in (1, 2):
            await tab.fill(f'[name="text:q{n}"]', f"Mine {n}")
        # Where the message box comes back once the answer's text loses the focus.
        await tab.evaluate(
            "document.querySelector('[data-give-all]').scrollIntoView({block: 'end'})"
        )
        await tab.tap("[data-give-all]")
        for n in (0, 1):
            await expect(tab.locator("[data-outcome]").nth(n)).to_contain_text("Not known")
        assert checks and await tab.is_disabled('[name="text:q1"]')
        assert await tab.is_disabled('[name="text:q2"]')
        if closed:
            current[0] = None
            await tab.locator(".chat-question").wait_for(state="detached")
        # The first request came through after all, without the one answered elsewhere.
        told = {"state": "read", "given": ["q1"]}
        await tab.reload()
        if closed:
            note = tab.locator("[data-closed-answers] p")
            await note.filter(has_text="Mine 2").wait_for()
            assert await note.count() == 1
        else:
            await tab.get_by_text("Already answered or changed elsewhere.").wait_for()
            assert await tab.input_value('[name="text:q2"]') == "Mine 2"
            assert await tab.is_disabled('[name="text:q1"]')


@pytest.mark.parametrize("stopped_by", ["upload", "answer"])
async def test_w5_a_wake_that_does_not_go_can_be_pressed_again(page, monkeypatch, stopped_by):  # noqa: F811
    from types import SimpleNamespace

    wake = SimpleNamespace(cost="3", stamp="current")
    monkeypatch.setattr("agentdeck.web.routes_pages._cold_chat", lambda *_: wake)
    held = asyncio.Event()

    async def slow(route):
        await held.wait()
        await route.abort()

    async def refuse(route):
        await route.fulfill(status=422, json={"detail": "The chat has no available session."})

    async with _opened(page.app) as tab:
        tab.set_default_timeout(4000)
        cost = tab.locator("[data-chat-cost]")
        await tab.fill(BOX, "first")
        await tab.press(BOX, "Enter")
        await cost.wait_for()
        if stopped_by == "upload":
            await tab.route("**/uploads/**", slow)
            await tab.set_input_files(
                "[data-chat-upload]", {"name": "a.txt", "mimeType": "text/plain", "buffer": b"a"}
            )
            await tab.click("[data-chat-wake]")
            await tab.get_by_text("Wait for uploads").wait_for()
        else:
            await tab.route(MESSAGES, refuse)
            async with tab.expect_response(MESSAGES):
                await tab.click("[data-chat-wake]")
            await tab.fill(BOX, "second")
        await tab.press(BOX, "Enter")
        await cost.wait_for()
        held.set()


@pytest.mark.parametrize("mode", ["side", "cut"])
async def test_a_writing_page_opens_over_a_chat_with_a_work(page, monkeypatch, mode):  # noqa: F811
    """#6964: the empty side chat and a new Work from a reply have the chat's own address, and
    are no page to step back from (#6231). A link to the chat already shown still is."""
    from agentdeck.models import IssueRef
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["claude_code"], "fork_refusal", lambda *_: None)
    if mode == "side":
        page.write(*(line(f"older {n}") for n in range(900)))
    page.write(line("finished"), line("another", "user"))
    page.state.set_issues(A, (IssueRef("o/r", 1),))

    async def shown(tab, writing: bool) -> None:
        await tab.wait_for_function(
            """writing => document.readyState === 'complete' &&
              !!document.querySelector('.session-layout[data-dock] .phone-work .work-main') &&
              !!document.querySelector('.session-detail[data-chat-ready]') &&
              new URLSearchParams(location.search).has('writing') === writing &&
              typeof (history.state || {}).agentdeckDepth === 'number'""",
            arg=writing,
        )

    async with _opened(page.app) as tab:
        tab.set_default_timeout(5000)
        await shown(tab, False)
        earlier = tab.locator("[data-chat-earlier]")
        if mode == "side":
            assert await earlier.is_visible()
        press = "[data-side-mode=side]" if mode == "side" else "[data-chat-cut]:visible"
        await tab.locator(press).first.tap()
        await shown(tab, True)
        assert f"writing={mode}" in tab.url
        await _shot(tab, f"writing-{mode}")
        if mode == "side":
            assert await tab.locator(".side-view-head").is_visible()
            assert await earlier.is_hidden()
            await earlier.evaluate("button => button.hidden = true")
            await _introduced(tab)
            await tab.locator("[data-chat-earlier]:not([hidden])").wait_for(state="attached")
            for width in (390, 320, 1280):
                await tab.set_viewport_size({**PHONE, "width": width})
                assert await earlier.is_hidden()
                await _shot(tab, f"empty-side-{width}")
            await tab.set_viewport_size(PHONE)
        await tab.locator(".side-switch a").first.tap()
        await shown(tab, False)
        await tab.go_back()  # Main was a step of its own, wherever the writing page came from
        await shown(tab, True)
        await tab.go_back()
        await shown(tab, False)
        await tab.evaluate(
            "window.__left = true; location.assign(location.pathname + '?from=note')"
        )
        await tab.wait_for_function("!window.__left && !location.search")
        await shown(tab, False)


async def test_a_live_update_keeps_the_box_under_a_work(page):  # noqa: F811
    """#6964: htmx finds the box it keeps by "#" and its id, so the id must be a valid selector."""
    from dataclasses import replace

    from agentdeck.models import Capability, IssueRef

    for key in (A, B):
        session = page.state.sessions[key]
        page.state.sessions[key] = replace(
            session, capabilities=session.capabilities | {Capability.INJECT}
        )
    page.state.set_issues(A, (IssueRef("o/r", 1),))
    async with _opened(page.app, PATH) as tab:
        tab.set_default_timeout(5000)
        box = tab.locator("#work-sec-issue [data-chat-compact] textarea")
        await box.wait_for(state="attached")
        await tab.locator(".dock-handle").tap()
        await box.fill("half a thought")
        await box.evaluate("x => { x.focus(); x.setSelectionRange(2, 4); window.__box = x; }")
        await tab.evaluate(
            """async () => {
              const at = document.querySelector('.phone-work .work-main').dataset.workId;
              const page = await (await fetch('/works/' + encodeURIComponent(at))).text();
              const fresh = new DOMParser().parseFromString(page, 'text/html')
                .querySelector('#work-sec-issue').innerHTML;
              htmx.swap('#work-sec-issue', fresh + '<i data-newer></i>', {swapStyle: 'innerHTML'});
            }"""
        )
        await tab.locator("#work-sec-issue [data-newer]").wait_for(state="attached")
        assert await box.evaluate(
            "x => [x === window.__box, document.activeElement === x, x.value, x.selectionStart]"
        ) == [True, True, "half a thought", 2]


@pytest.mark.parametrize("side", [False, True])
async def test_phone_typing_clears_send(page, monkeypatch, side):  # noqa: F811
    from agentdeck.providers import PROVIDERS

    monkeypatch.setattr(PROVIDERS["claude_code"], "fork_refusal", lambda *_: None)
    page.write(line("finished"))
    async with _opened(page.app, PATH + ("?writing=side" if side else "")) as tab:
        assert await tab.locator(".chat-writer.side-mode").count() == int(side)
        await tab.fill(BOX, "A long message that wraps across several lines on my phone. " * 3)
        await tab.set_viewport_size({"width": 390, "height": 420})
        await tab.wait_for_selector(".session-detail.keyboard-up")
        assert await tab.locator(BOX).evaluate("""box => {
            const send = box.closest('.chat-writer').querySelector('.chat-send');
            const padding = parseFloat(getComputedStyle(box).paddingRight);
            const edge = box.getBoundingClientRect().right - padding;
            if (getComputedStyle(box.closest(".chat-writer")).marginTop !== "4px") return false;
            return edge < send.getBoundingClientRect().left;
        }""")
        await tab.set_viewport_size(PHONE)
        await tab.wait_for_selector(".session-detail.keyboard-up", state="detached")
        assert (
            await tab.locator(BOX).evaluate("box => getComputedStyle(box).paddingRight") == "12px"
        )
