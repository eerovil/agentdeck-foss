"""On a phone a chat and its Work are one page (#6187): the chat opens first, docked over the
place its Work is then read into (#6688), and the chat's one connection keeps both current."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
import test_work_ui as ui

from agentdeck.models import Capability
from agentdeck.web import routes_sse, routes_works, work_view
from agentdeck.web.work_view import work_href
from agentdeck.work import WorkRef

WORKER = "claude_code:test:worker"
MANUAL = "claude_code:test:manual"
IN_PLACE = {"x-agentdeck-session-navigation": "detail"}
NAMES_WORK = f'data-chat-work-path="{work_href(ui.WORK.work_id)}"'


def test_a_chats_page_names_its_work_and_never_waits_for_it(tmp_path, monkeypatch, caplog):
    """O1/O2 (#6688): opening a chat builds no Work. The page says which one to read, for a whole
    page and an in-place open alike; a pane, a chat of no Work and another deck's name none."""
    from agentdeck.web import routes_pages

    app = ui._browser_app(tmp_path)
    monkeypatch.setattr(routes_works, "work_page_view", pytest.fail)
    monkeypatch.setattr(routes_pages, "SLOW_PAGE_MS", -1)
    client = ui._client(app)
    chat = app.state.app_state.chat_for_session(WORKER)
    for path in (f"/sessions/{WORKER}", f"/chats/{chat.chat_id}"):
        for headers in ({}, IN_PLACE):
            page = client.get(path, headers=headers)
            assert page.status_code == 200 and NAMES_WORK in page.text
            assert "data-chat-work " not in page.text
            assert "With-Work" not in page.headers["Vary"]
            assert "X-AgentDeck-Session-Navigation" in page.headers["Vary"]
    assert "navigation=in_place" in caplog.text and " work=" not in caplog.text
    assert "data-chat-work-path" not in client.get(f"/sessions/{WORKER}?pane=extra").text
    assert "data-chat-work-path" not in client.get(f"/sessions/{MANUAL}").text
    monkeypatch.setattr(routes_works, "other_deck_work", lambda app, ref: object())
    other = client.get(f"/sessions/{WORKER}").text
    assert "data-chat-work-path" not in other
    assert f'<a class="session-work-link" href="{work_href(ui.WORK.work_id)}"' in other


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "phone", "pane"])
async def test_chat_keeps_serving_during_suggestion_reads(tmp_path, monkeypatch, mode, caplog):
    from agentdeck import composer_suggestions as discovery

    app = _long_chat(tmp_path)
    chat = app.state.app_state.chat_for_session(WORKER)
    phone = mode == "phone"
    path = f"/chats/{chat.chat_id}" if phone else f"/sessions/{WORKER}"
    monkeypatch.setattr("agentdeck.web.routes_pages.SLOW_PAGE_MS", -1)
    if mode == "pane":
        path += "?pane=extra"
    command = tmp_path / ".claude" / "commands" / "example.md"
    if phone:
        command = tmp_path / ".claude" / "skills" / "example" / "SKILL.md"
    command.parent.mkdir(parents=True, exist_ok=True)
    command.write_text("---\ndescription: Example command\n---\n")
    monkeypatch.setattr(discovery, "_project_roots", lambda cwd: (tmp_path,))
    loop = asyncio.get_running_loop()
    metadata = discovery._metadata
    resumed = threading.Event()

    def delayed_read(file):
        if file == command:
            loop.call_soon_threadsafe(resumed.set)
            assert resumed.wait(1), "server loop blocked by suggestion discovery"
        return metadata(file)

    monkeypatch.setattr(discovery, "_metadata", delayed_read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        page = await client.get(path, headers=IN_PLACE if phone else {})
    assert resumed.is_set()
    assert "Example command" in page.text
    if mode != "pane":
        assert " suggestions=" in caplog.text and "composer_suggestions.queue=" in caplog.text
        assert "composer_suggestions.resume=" in caplog.text


@pytest.mark.asyncio
async def test_interrupting_a_worker_freezes_just_that_opens_trace(monkeypatch):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    first, second = work_view.StepTimes(), work_view.StepTimes()

    def read():
        first.begin("epic.sql")
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)
        first.begin("epic.cache")
        loop.call_soon_threadsafe(finished.set)

    pending = asyncio.create_task(work_view._page_thread(first, read))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await work_view._page_thread(second, str, 1)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        snapshot = first.trace(interrupted=True)
    finally:
        release.set()
    await asyncio.wait_for(finished.wait(), 5)
    assert "epic.cache" in first.trace()
    assert "epic.sql=" in snapshot and snapshot.endswith("(unfinished)")
    assert "epic.cache" not in snapshot and "resume" not in snapshot and "str" not in snapshot
    assert "str.resume=" in second.trace() and "epic" not in second.trace()

    def unavailable():
        raise OSError

    monkeypatch.setattr(work_view.os, "getloadavg", unavailable)
    assert "load1=unknown" in second.summary()


@pytest.mark.asyncio
async def test_the_chats_connection_brings_the_works_changes(tmp_path, monkeypatch):
    """``sig`` puts the Work's sections on the chat's connection: only what moved, all of them
    after a break, and a Work build that fails is tried again while the messages go on."""
    app = ui._browser_app(tmp_path)
    await app.state.work_overview.refresh()

    class _Request:
        headers: dict[str, str] = {}

        def __init__(self):
            self.app = app

        async def is_disconnected(self):
            return False

    view = await routes_works.work_page_view(_Request(), ui.WORK)
    app.state.control_db.set_work_title(ui.WORK.work_id, "Renamed since")
    await app.state.work_overview.refresh()  # as the rename route does

    async def names(sig, count):
        stream = routes_works.chat_work_events(_Request(), ui.WORK.work_id, sig, retry_s=0)
        got = [await asyncio.wait_for(anext(stream), 5) for _ in range(count)]
        await stream.aclose()
        return got

    (only,) = await names(view["signature"], 1)
    assert only.startswith("event: work-status") and "Renamed since" in only
    every = await names("", len(view["sections"]))
    assert {e.split("\n", 1)[0] for e in every} == {
        f"event: work-{name}" for name, _ in view["sections"]
    }

    real, tries = routes_works._work_stream, []

    def failing(*args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            raise RuntimeError("no build")
        return real(*args, **kwargs)

    monkeypatch.setattr(routes_works, "_work_stream", failing)
    assert "Renamed since" in (await names(view["signature"], 1))[0]
    assert len(tries) == 2

    # The route: with ``sig`` the two are joined, and a returning browser names none.
    seen = []

    async def work_events(request, work_id, sig, *, name_chat=False):
        seen.append((work_id, sig))
        yield "work"

    async def chat_events(request, key, *, after_seq, work=""):
        seen.append(work)
        yield "chat"

    monkeypatch.setattr(routes_sse, "chat_work_events", work_events)
    monkeypatch.setattr(routes_sse, "_session_stream", chat_events)
    for headers, sig, expect in (
        ({}, "status-1", ["", ("w", "status-1")]),
        ({"last-event-id": "7"}, "status-1", ["", ("w", "")]),
        ({}, None, ["w"]),
    ):
        request = _Request()
        request.headers = headers
        response = await routes_sse.session_events(request, WORKER, work="w", sig=sig)
        assert "chat" in [event async for event in response.body_iterator]
        assert sorted(seen, key=str) == sorted(expect, key=str)
        seen.clear()


@pytest.mark.asyncio
async def test_the_chat_decides_when_the_shared_connection_ends():
    closed = []

    async def source(name, *events, then=None):
        try:
            for event in events:
                yield event
            if then is None:
                await asyncio.sleep(60)
            elif isinstance(then, Exception):
                raise then
        finally:
            closed.append(name)

    async def read(chat, work):
        got = []
        try:
            async for event in routes_sse._with_work(chat, work):
                got.append(event)
        except RuntimeError as error:
            got.append(str(error))
        return got

    end = "end"
    # The Work ending or failing leaves the chat's events coming.
    for then in (end, RuntimeError("work")):
        got = await read(source("chat", "a", "b", "c", then=end), source("work", "w", then=then))
        assert [e for e in got if e != "w"] == ["a", "b", "c"]
    # The chat ending or failing ends both, and nothing is left running.
    assert (await read(source("chat", "a", then=end), source("work")))[-1] == "a"
    assert (await read(source("chat", then=RuntimeError("lost")), source("work")))[-1] == "lost"
    # A reader that goes away closes both.
    closed.clear()
    stream = routes_sse._with_work(source("chat", "a"), source("work"))
    assert await anext(stream) == "a"
    await asyncio.sleep(0)
    await stream.aclose()
    assert sorted(closed) == ["chat", "work"]


# --- in a browser ------------------------------------------------------------------------------


def _long_chat(tmp_path):
    """The Work's chat with enough messages to scroll, and a box to write in."""
    app = ui._browser_app(tmp_path)
    folder = tmp_path / "projects" / "-tmp"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "worker.jsonl"
    path.write_text(
        "".join(
            json.dumps(
                {
                    "type": "user",
                    "uuid": f"u{i}",
                    "timestamp": (ui.NOW - timedelta(minutes=60 - i)).isoformat(),
                    "message": {"role": "user", "content": f"Message {i}"},
                }
            )
            + "\n"
            for i in range(40)
        )
    )
    state = app.state.app_state
    session = state.sessions[WORKER]
    state.update_session(
        replace(
            session,
            last_activity=ui.NOW,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
        )
    )
    app.state.config.inject.enabled = True
    return app


_LOOK = """() => {
    const chat = document.querySelector('.session-layout > .session-detail');
    return {size: chat.parentElement.dataset.dock, top: chat.offsetTop, tall: chat.clientHeight,
      room: chat.parentElement.clientHeight,
      atEnd: chat.scrollHeight - chat.scrollTop - chat.clientHeight < 5};
}"""


async def _settled(page, size):
    await page.wait_for_function(
        "size => document.querySelector('.session-layout')?.dataset.dock === size"
        " && document.getAnimations().length === 0",
        arg=size,
    )
    return await page.evaluate(_LOOK)


async def _pull(page, touch, selector, to, *, moves=True, slow=False):
    box = await page.locator(selector).bounding_box()
    start = box["y"] + box["height"] / 2
    steps = [("touchStart", start), ("touchMove", (start + to) / 2), ("touchMove", to)]
    for kind, y in steps if moves else (steps[0], steps[2]):
        await touch.send(
            "Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": 120, "y": y}]}
        )
        if slow:
            await page.wait_for_timeout(500)
    await touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_phone_docks_the_chat_over_its_work(tmp_path):
    """One page and one connection; three sizes by its handle and header, kept over a reload;
    the keyboard gives the chat the whole room and hands it back; a live change of the Work
    leaves what is being typed in it."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _long_chat(tmp_path)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 390, "height": 844}, has_touch=True, service_workers="block"
        )
        page = await context.new_page()
        asked: list[str] = []
        page.on("request", lambda request: asked.append(request.url.removeprefix(base)))
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        asked.clear()
        await page.locator(f'[data-work-id="{ui.WORK.work_id}"] a.fr-body').first.click()
        # The chat over the whole screen (#6337), one connection for both, the Work read once.
        full = await _settled(page, "full")
        assert full["top"] == 0 and full["atEnd"]
        await page.locator(".phone-work .wd-title").wait_for(state="attached")
        await page.wait_for_function("document.body.getAttribute('sse-connect').includes('&sig=')")
        assert [url for url in asked if url.startswith(("/works/", "/events/works/"))] == [
            work_href(ui.WORK.work_id)]
        assert "&sig=epic-" in [url for url in asked if url.startswith("/events/sessions/")][-1]
        # A tap on the handle brings the Work in view, half the screen each.
        await page.locator(".dock-handle").click()
        half = await _settled(page, "half")
        assert 0.4 < half["top"] / half["room"] < 0.55 and half["atEnd"]

        # The chat's top is one bar in a colour neither the Work nor the chat has (#6216).
        handle, head, chat, work = await page.evaluate(
            """() => ['.dock-handle', '.session-detail-head', '.session-detail', '.phone-work'].map(
                 name => getComputedStyle(document.querySelector(name)).backgroundColor)"""
        )
        assert handle == head and handle not in (chat, work)

        # A live change of the Work comes on that connection.
        app.state.control_db.set_work_title(ui.WORK.work_id, "Renamed while reading")
        await app.state.work_overview.refresh()
        await page.locator(".phone-work .wd-title", has_text="Renamed while reading").wait_for()
        # The Work has no second way to the chat below it: one handle on the page.
        assert await page.locator(".phone-work .wd-open-chat:visible").count() == 0
        assert await page.locator(".dock-handle").count() == 1

        touch = await context.new_cdp_session(page)
        await _pull(page, touch, ".dock-handle", 800)
        low = await _settled(page, "low")
        assert low["top"] > 0.6 * low["room"] and low["atEnd"]
        assert await page.locator("#inject-message").is_visible()
        await page.reload()
        assert (await _settled(page, "low"))["top"] == low["top"]
        await _pull(page, touch, ".session-detail-head", 90)
        assert (await _settled(page, "full"))["top"] == 0
        assert await page.locator(".phone-work").evaluate("el => el.inert")
        # A tap on the handle goes between full and half; a tiny pull settles where it was.
        handle = page.locator(".dock-handle")
        await handle.click()
        half = await _settled(page, "half")
        assert not await page.locator(".phone-work").evaluate("el => el.inert")
        top = (await page.locator(".dock-handle").bounding_box())["y"]
        await _pull(page, touch, ".dock-handle", top + 40)
        assert (await _settled(page, "half"))["top"] == half["top"]

        # A pull up from half opens the chat, however short or slow (#6227). From low a quick one
        # does, also when the phone reports it as one jump; a slow one stays where it is let go.
        top = (await page.locator(".dock-handle").bounding_box())["y"]
        await _pull(page, touch, ".dock-handle", top - 60, slow=True)
        await _settled(page, "full")
        for moves in (True, False):
            await _pull(page, touch, ".dock-handle", 800)
            await _settled(page, "low")
            top = (await page.locator(".dock-handle").bounding_box())["y"]
            await _pull(page, touch, ".dock-handle", top - 120, moves=moves)
            await _settled(page, "full")
        await _pull(page, touch, ".dock-handle", 800)
        await _settled(page, "low")
        await _pull(page, touch, ".dock-handle", 440, slow=True)
        await _settled(page, "half")
        # The same the other way: down from half, or quickly from full, leaves the Work.
        top = (await page.locator(".dock-handle").bounding_box())["y"]
        await _pull(page, touch, ".dock-handle", top + 80, slow=True)
        await _settled(page, "low")
        for moves in (True, False):
            await _pull(page, touch, ".dock-handle", 90)
            await _settled(page, "full")
            top = (await page.locator(".dock-handle").bounding_box())["y"]
            await _pull(page, touch, ".dock-handle", top + 140, moves=moves)
            await _settled(page, "low")
        await _pull(page, touch, ".dock-handle", 90)
        await _settled(page, "full")
        await _pull(page, touch, ".dock-handle", 440, slow=True)
        await _settled(page, "half")

        # The keyboard: the whole room for the chat, its newest message in view, then back.
        await _pull(page, touch, ".dock-handle", 800)
        await _settled(page, "low")
        await page.locator("#inject-message").click()
        await page.set_viewport_size({"width": 390, "height": 480})
        await page.locator(".session-detail.keyboard-up").wait_for()
        assert (await _settled(page, "low"))["top"] == 0
        assert (await page.evaluate(_LOOK))["atEnd"]
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.locator(".session-detail:not(.keyboard-up)").wait_for()
        back = await _settled(page, "low")
        assert back["top"] == low["top"] and back["atEnd"]

        # Typing in the Work: the chat steps aside, and a live change leaves the text alone.
        await page.locator(".phone-work .wd-more-open").first.click()
        name = page.locator("#work-rename input[name=title]")
        await name.fill("Half a na")
        await page.set_viewport_size({"width": 390, "height": 480})
        await page.locator(".session-layout.work-typing").wait_for()
        app.state.control_db.set_work_title(ui.WORK.work_id, "Renamed again")
        await app.state.work_overview.refresh()
        await page.locator(".phone-work .wd-title", has_text="Renamed again").wait_for()
        assert await name.input_value() == "Half a na"
        assert await name.evaluate("el => document.activeElement === el")
        await page.set_viewport_size({"width": 390, "height": 844})
        await page.locator(".session-layout:not(.work-typing)").wait_for()
        await browser.close()


LINES = "() => [...document.querySelectorAll('.session-detail .ev')].map(e => e.innerText)"


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1440])
async def test_a_chat_opens_and_is_used_before_its_work(tmp_path, width):
    """O1-O5 (#6688). With the Work held back the chat is read, scrolled and typed in; the Work
    then fills its place and leaves all of that, and the chat's lines, as they were. One that
    fails says so and comes on Try again. One that lands after another chat opened is dropped."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _long_chat(tmp_path)
    await app.state.work_overview.refresh()
    phone = width < 1000
    place = ".phone-work" if phone else ".front-columns > .work-column"
    answers: list[str] = []
    gate = [asyncio.Event()]
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async def answer(route):
        held = gate[0]
        answers.append("asked")
        await held.wait()
        if gate[0] is not held or getattr(held, "fails", False):
            await route.fulfill(status=500, body="no")
        else:
            await route.continue_()

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 844}, service_workers="block"
        )

        async def shot(name):
            if shots:
                await page.screenshot(path=f"{shots}/issue-6688-{name}-{width}.png")

        await page.add_init_script(ui._SOURCE_LOG)
        await page.route(f"**{work_href(ui.WORK.work_id)}", answer)
        await page.goto(base + "/sessions/" + WORKER + ("#work" if phone else ""))
        waiting = page.locator(f"{place} [role=status]", has_text="Opening")
        await waiting.wait_for()
        box = page.locator("#inject-message")
        await box.fill("typed before the Work")
        detail = page.locator(".session-detail")
        await detail.evaluate("el => { el.scrollTop = 200; }")
        await page.wait_for_timeout(300)
        state = """() => { const el = document.querySelector('.session-detail');
          return {top: Math.round(el.scrollTop), left: el.getBoundingClientRect().left,
                  y: el.getBoundingClientRect().top, width: el.clientWidth,
                  text: document.getElementById('inject-message').value,
                  focus: document.activeElement.id}; }"""
        before, lines = await page.evaluate(state), await page.evaluate(LINES)
        assert before["text"] and before["focus"] == "inject-message" and len(lines) > 5
        await shot("1-waiting")
        # It fails: the place says so, the chat is untouched.
        gate[0].fails = True
        gate[0].set()
        alert = page.locator(f"{place} [role=alert]")
        await alert.wait_for()
        assert "The Work could not be shown" in await alert.inner_text()
        await shot("2-failed")
        assert await page.evaluate(state) == before
        gate[0] = asyncio.Event()
        await alert.locator("button").evaluate("el => el.click()")
        await waiting.wait_for()
        gate[0].set()
        await page.locator(f"{place} .wd-title").wait_for()
        await page.wait_for_function(f"() => ({ui._SHARED_STREAM})(({ui._OPEN_STREAMS})())")
        await page.wait_for_timeout(300)
        assert await page.evaluate(state) == before
        assert await page.evaluate(LINES) == lines
        assert await page.evaluate("window.__doubled") == []
        await shot("3-filled")

        # Another chat opened first: the late Work goes nowhere.
        gate[0] = asyncio.Event()
        answers.clear()
        await (page.reload() if phone else page.goto(base + "/sessions/" + WORKER))
        await waiting.wait_for(state="attached")
        if phone:
            await page.evaluate(
                "path => AgentDeckSessionNavigation.open(path)", "/sessions/" + MANUAL)
            await page.locator(f'.session-detail[data-session-key="{MANUAL}"]').wait_for()
        else:
            await page.locator(
                f'.front-rows [data-work-id="{ui.OTHER.work_id}"] a.fr-body').first.click()
            await page.locator(
                f'{place} .work-main[data-work-id="{ui.OTHER.work_id}"]').wait_for()
        gate[0].set()
        await page.wait_for_timeout(300)
        assert await page.locator(f'.work-main[data-work-id="{ui.WORK.work_id}"]').count() == 0
        assert answers == ["asked"]
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_pressed_row_shows_its_chat_before_its_work(tmp_path):
    """O3 (#6688): on a computer the chat stands beside the loading Work, is read once, and is
    left alone when the Work comes; a Work that fails leaves the chat and says so, also when
    it fails before the chat is there (O4)."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _long_chat(tmp_path)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        for fails, first in ((False, False), (True, False), (True, True)):
            page = await browser.new_page(
                viewport={"width": 1440, "height": 900}, service_workers="block"
            )
            await page.add_init_script(ui._SOURCE_LOG)
            asked: list[str] = []
            page.on("request", lambda request, asked=asked: asked.append(
                request.url.removeprefix(base)))
            gate, chat = asyncio.Event(), asyncio.Event()

            async def hold_chat(route, *, chat=chat):
                await chat.wait()
                await route.continue_()

            async def answer(route, *, gate=gate, fails=fails):
                await gate.wait()
                await (route.fulfill(status=500, body="no") if fails else route.continue_())

            await page.route(f"**{work_href(ui.WORK.work_id)}", answer)
            await page.goto(base + "/")
            await page.wait_for_function("window.htmx")
            await page.route(re.compile("/(chats|sessions)/"), hold_chat)
            asked.clear()
            row = page.locator(f'[data-work-id="{ui.WORK.work_id}"] a.fr-body').first
            if first:
                async with page.expect_response(f"**{work_href(ui.WORK.work_id)}"):
                    gate.set()
                    await row.click()
                await page.wait_for_timeout(300)
                assert await page.locator(".session-detail").count() == 0
            else:
                await row.click()
            chat.set()
            await page.locator(f'.session-detail[data-session-key="{WORKER}"]').wait_for()
            assert await page.locator(".work-column[data-work-loading]").count() == 1
            await page.locator("#inject-message").fill("typed before the Work")
            gate.set()
            if fails:
                await page.locator(".work-column [role=alert]").wait_for()
            else:
                await page.locator(".work-column .wd-title").wait_for()
                await page.wait_for_function(
                    f"() => ({ui._SHARED_STREAM})(({ui._OPEN_STREAMS})())")
            await page.wait_for_timeout(300)
            assert await page.locator("#inject-message").input_value() == "typed before the Work"
            assert await page.evaluate("document.activeElement.id") == "inject-message"
            assert len([u for u in asked if u.startswith(("/chats/", "/sessions/"))]) == 1
            assert await page.evaluate("decodeURIComponent(location.pathname)") == (
                "/works/" + ui.WORK.work_id)
            assert await page.evaluate("window.__doubled") == []
            await page.close()
        await browser.close()


EPIC, UNSTARTED = WorkRef("eerovil/agentdeck", 2100), WorkRef("eerovil/agentdeck", 2152)


def _epic_app(tmp_path):
    """An epic of three parts: two with a chat, one that no agent has started."""
    app = _long_chat(tmp_path)
    parts = {ui.WORK: "The open row", ui.OTHER: "Search the list", UNSTARTED: "Sort the list"}
    api = "https://api.github.com/repos/eerovil/agentdeck/issues/2100"
    records = {
        (ref.repository, ref.number): {
            "title": title, "state": "open", "is_pr": False, "parent": api}
        for ref, title in parts.items()
    }
    records[(EPIC.repository, EPIC.number)] = {
        "title": "A better list", "state": "open", "is_pr": False,
        "subIssues": {"total": 3, "completed": 0},
    }
    listed = tuple(
        {"repository": ref.repository, "number": ref.number, "title": title, "state": "open"}
        for ref, title in parts.items()
    )

    async def unchanged(_refs):
        return False

    async def sub_issues(_repository, number):
        return listed if number == EPIC.number else ()

    issues = app.state.issues
    issues.cached_issues = lambda refs: {ref: records[ref] for ref in refs if ref in records}
    issues.refresh_stale_issue_records = unchanged
    issues.sub_issues = sub_issues
    issues.held_sub_issues = lambda _repository, number: (
        listed if number == EPIC.number else (), True)
    return app


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1440])
async def test_an_epics_line_opens_its_other_parts_in_place(tmp_path, width):
    """One line over the Work; its list opens another part's Work and chat in place, keeping a
    phone's chat at its size; Back leaves it; a live change leaves an open list open; a part with
    no chat opens as a Work by itself."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _epic_app(tmp_path)
    await app.state.work_overview.refresh()
    phone = width < 1000
    over = ".phone-work" if phone else ".front-columns > .work-column"
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 900}, service_workers="block"
        )
        await page.goto(base + work_href(ui.WORK.work_id))

        def work(ref):
            return page.locator(f'{over} .work-main[data-work-id="{ref.work_id}"]')

        await work(ui.WORK).wait_for()
        fold = page.locator(f"{over} .wd-epic details")
        await fold.wait_for()
        assert "A better list" in await fold.locator("summary").inner_text()
        await page.evaluate("window.__same = true")
        if phone:
            await _settled(page, "full")
            await page.locator(".dock-handle").click()
            await _settled(page, "half")
        await fold.locator("summary").click()
        assert await fold.locator("[data-epic-part]").count() == 3
        app.state.control_db.set_work_title(ui.WORK.work_id, "Renamed under the list")
        await app.state.work_overview.refresh()
        await page.locator(f"{over} .wd-title", has_text="Renamed under the list").wait_for()
        assert await fold.get_attribute("open") is not None
        if phone:
            await page.evaluate("AgentDeckWorkDock.resize('low')")
        await fold.locator(f'[data-epic-part="{ui.OTHER.work_id}"] a').click()
        await work(ui.OTHER).wait_for()
        chat = page.locator('.session-detail[data-session-key="claude_code:test:cleanup"]')
        await chat.wait_for()
        assert await page.evaluate("window.__same") is True
        assert await fold.get_attribute("open") is None  # picked: the list is done with
        if phone:
            assert (await _settled(page, "low"))["size"] == "low"
        await page.go_back()
        if phone:
            await work(ui.WORK).wait_for()
            await page.locator(f'.session-detail[data-session-key="{WORKER}"]').wait_for()
        else:
            await work(EPIC).wait_for()  # on a computer Back from a part is its epic (#3691)

        await fold.locator("summary").click()
        await fold.locator(f'[data-epic-part="{UNSTARTED.work_id}"] a').click()
        where = "body.work-page" if phone else over
        await page.locator(
            f'{where} .work-main[data-work-id="{UNSTARTED.work_id}"] .wd-epic').wait_for()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_computer_opens_a_work_and_its_chat_with_one_load(tmp_path):
    """The computer's columns are the phone's page laid out wide: a press asks for the chat and
    its Work once each and one connection keeps both; another Work's chat, or none, leaves
    the Work a connection of its own; and a chat that fails leaves the Work live."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _long_chat(tmp_path)
    await app.state.work_overview.refresh()
    open_streams = f"""() => ({ui._OPEN_STREAMS})().filter(u => u !== '/events?view=works-chats')"""
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 1440, "height": 900}, service_workers="block"
        )
        await page.add_init_script(ui._SOURCE_LOG)
        asked: list[str] = []
        page.on("request", lambda request: asked.append(request.url.removeprefix(base)))
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        asked.clear()
        row = page.locator(f'[data-work-id="{ui.WORK.work_id}"] a.fr-body').first
        await row.click()
        await page.locator(f'.session-detail[data-session-key="{WORKER}"]').wait_for()
        shared = f"() => ({ui._SHARED_STREAM})(({open_streams})())"
        await page.wait_for_function(shared)
        assert [url for url in asked if url.startswith(("/works/github", "/events/works/"))] == [
            work_href(ui.WORK.work_id)]
        title = page.locator(".work-column .wd-title")

        async def follows(name):
            app.state.control_db.set_work_title(ui.WORK.work_id, name)
            await app.state.work_overview.refresh()
            await title.filter(has_text=name).wait_for()

        await follows("Brought by the chat")

        # A chat of no Work beside it: the column follows its Work by itself.
        alone = f"""() => {{ const open = ({open_streams})();
          return open.filter(u => u.startsWith('/events/works/')).length === 1
            && !open.some(u => u.includes('&sig=')); }}"""
        await page.evaluate(
            "path => AgentDeckSessionNavigation.open(path)", "/sessions/" + MANUAL)
        await page.locator(f'.session-detail[data-session-key="{MANUAL}"]').wait_for()
        await page.wait_for_function(alone)
        await follows("On its own")
        # Its own chat again: one connection again.
        await page.go_back()
        await page.locator(f'.session-detail[data-session-key="{WORKER}"]').wait_for()
        await page.wait_for_function(shared)
        await follows("Together again")
        await page.close()

        # The chat cannot be read: the Work comes by itself and stays live.
        page = await browser.new_page(
            viewport={"width": 1440, "height": 900}, service_workers="block"
        )
        await page.add_init_script(ui._SOURCE_LOG)
        for path in ("**/sessions/claude*", "**/chats/*"):
            await page.route(path, lambda route: route.fulfill(status=500, body="no"))
        title = page.locator(".work-column .wd-title")
        await page.goto(base + "/")
        await page.wait_for_function("window.htmx")
        await page.locator(f'[data-work-id="{ui.WORK.work_id}"] a.fr-body').first.click()
        await title.wait_for()
        await page.wait_for_function(alone)
        await follows("Without its chat")
        await browser.close()
