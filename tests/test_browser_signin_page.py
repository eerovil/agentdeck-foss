"""The deck's sign-in page for the shared agent browser (`web/routes_browser.py`, #5942)."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from agentdeck.web import routes_browser as rb


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTDECK_BROWSER_DIR", str(tmp_path))
    return tmp_path


def _client(monkeypatch):
    app = FastAPI()
    app.state.accounts = []
    monkeypatch.setattr(rb, "_asking_chat", lambda request, login: None)
    app.include_router(rb.router)
    monkeypatch.setattr(rb, "get_templates", lambda request: _Templates())
    return TestClient(app)


class _Templates:
    def TemplateResponse(self, request, name, context):  # noqa: N802 - Starlette's name
        from fastapi.responses import HTMLResponse

        return HTMLResponse(
            json.dumps({"login": bool(context["login"]), "until": context["until"]})
        )


def test_nothing_is_driven_without_open_sign_in_time(state, monkeypatch):
    client = _client(monkeypatch)
    (state / "browser.json").write_text(json.dumps({"pid": 1, "port": 9}))
    assert client.post("/browser/input", json={"kind": "key", "key": "Enter"}).status_code == 409
    assert client.get("/browser/stream").status_code == 409
    (state / "login.json").write_text(json.dumps({"owner": "k", "until": time.time() - 1}))
    assert client.post("/browser/input", json={"kind": "key", "key": "Enter"}).status_code == 409
    assert client.get("/browser").json() == {"login": False, "until": ""}


KEY = "codex:test:sid"
SITE = "https://x.example/login"


def _sign_in(state, login_id="one", owner=KEY, left=1700.0, lease=True):
    until = time.time() + left
    login = {"id": login_id, "owner": owner, "until": until, "url": SITE}
    (state / "login.json").write_text(json.dumps(login))
    if lease:
        held = {"owner": owner, "token": "t", "expires": until}
        (state / "lease").write_text(json.dumps(held))


def _lease(state):
    return json.loads((state / "lease").read_text())


@pytest.fixture
async def deck(state, tmp_path):
    """The real deck with one chat, and the messages it would send."""
    import httpx
    from test_inject import _web_app

    app = _web_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        service = app.state.scheduled_messages

        def sent():
            since = datetime.now(UTC) - timedelta(hours=1)
            ids = service.ids_with_prefix_since("browser-done:", since)
            messages = [service.load_scheduled_message(message_id) for message_id in ids]
            chat = app.state.app_state.chat_identity_key(KEY)
            assert all(message.chat_id == chat for message in messages)
            return messages

        client.sent = sent
        yield client


async def test_the_page_names_the_chat_and_the_address(deck, state):
    _sign_in(state)
    page = (await deck.get("/browser")).text
    assert SITE in page and "asks you to sign in" in page
    assert "does not know" not in page
    _sign_in(state, owner="made-up")
    assert "does not know (made-up)" in (await deck.get("/browser")).text


@pytest.mark.parametrize("left", [1700.0, 30.0, -60.0])
async def test_done_wakes_the_chat_once_and_leaves_it_ten_minutes(deck, state, left):
    """Early in the sign-in, near its end, and just after it ran out."""
    _sign_in(state, left=left)
    answer = await deck.post("/browser/done?login=one")
    assert answer.json() == {"ok": True, "told": True}
    assert not (state / "login.json").exists()
    assert abs(_lease(state)["expires"] - time.time() - 600) < 5
    assert (await deck.post("/browser/done?login=one")).status_code == 409
    (message,) = deck.sent()
    assert SITE in message.text


async def test_two_presses_at_once_or_after_a_crash_send_one_message(deck, state):
    import asyncio

    _sign_in(state)
    answers = await asyncio.gather(*(deck.post("/browser/done?login=one") for _ in range(2)))
    assert 200 in {a.status_code for a in answers}
    _sign_in(state)  # as if the first press had died before it closed the sign-in
    assert (await deck.post("/browser/done?login=one")).json()["told"] is True
    assert len(deck.sent()) == 1


async def test_an_older_page_drives_nothing_in_a_newer_sign_in(deck, state):
    _sign_in(state, login_id="two")
    (state / "browser.json").write_text(json.dumps({"pid": 1, "port": 9}))
    before = _lease(state)
    press = {"kind": "key", "key": "Enter", "login": "one"}
    assert (await deck.post("/browser/input", json=press)).status_code == 409
    assert (await deck.get("/browser/stream?login=one")).status_code == 409
    for old in ("one", ""):
        assert (await deck.post(f"/browser/done?login={old}")).status_code == 409
    assert (state / "login.json").exists() and _lease(state) == before
    assert deck.sent() == []


async def test_done_gives_no_lease_back_and_an_unknown_chat_is_not_told(deck, state):
    other = {"owner": "codex:test:other", "token": "o", "expires": time.time() + 99}
    _sign_in(state, lease=False)
    assert (await deck.post("/browser/done?login=one")).status_code == 200
    assert not (state / "lease").exists()
    (state / "lease").write_text(json.dumps(other))
    _sign_in(state, login_id="two", owner="made-up", lease=False)
    answer = await deck.post("/browser/done?login=two")
    assert answer.json() == {"ok": True, "told": False}
    assert not (state / "login.json").exists() and _lease(state) == other
    assert len(deck.sent()) == 1


@pytest.mark.parametrize(
    "path",
    [
        "/browser/input",
        "/browser/done?login=one",
        "/pollers/demo/pause",
        "/pollers/demo/resume",
        f"/processes/containers/{'a' * 64}/stop",
        "/accounts/codex:test/auth/verify",
        "/accounts/codex:test/auth/login",
        "/accounts/codex:test/auth/code",
        "/accounts/codex:test/auth/cancel",
    ],
)
async def test_another_website_cannot_press_these_buttons(deck, state, path):
    _sign_in(state)
    for headers in ({"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}):
        assert (await deck.post(path, headers=headers)).status_code == 403
    assert (state / "login.json").exists()
    own = {"origin": "http://test", "sec-fetch-site": "same-origin"}
    for headers in (own, {}):  # the deck's own page, and a script
        assert (await deck.post(path, headers=headers)).status_code != 403


def test_pictures_go_after_a_day(tmp_path, monkeypatch):
    from agentdeck.web import uploads

    monkeypatch.setattr(uploads, "BROWSER_SHOT_DIR", tmp_path)
    now = time.time()
    for name, age in (("new.png", 86390), ("old.png", 86410), ("other.txt", 90000)):
        (tmp_path / name).touch()
        os.utime(tmp_path / name, (now - age, now - age))
    uploads.sweep_browser_pictures(now=now)
    assert {p.name for p in tmp_path.iterdir()} == {"new.png", "other.txt"}


def test_taps_are_fractions_of_the_tab_and_keys_a_fixed_list():
    events = rb.input_events({"kind": "click", "x": 0.5, "y": 2}, 1000, 800)
    assert [p["type"] for _, p in events] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert (events[1][1]["x"], events[1][1]["y"]) == (500, 800)  # clamped into the tab
    ((method, wheel),) = rb.input_events({"kind": "scroll", "dy": -3, "x": 0, "y": 0}, 1000, 800)
    assert wheel["deltaY"] < 0
    assert rb.input_events({"kind": "text", "text": "pw"}, 1, 1) == [
        ("Input.insertText", {"text": "pw"})
    ]
    enter = rb.input_events({"kind": "key", "key": "Enter"}, 1, 1)
    assert enter[0][1]["text"] == "\r" and enter[1][1]["type"] == "keyUp"
    for bad in (
        {"kind": "key", "key": "F12"},
        {"kind": "text", "text": ""},
        {"kind": "click", "x": "a", "y": 1},
        {"kind": "eval"},
    ):
        with pytest.raises(HTTPException) as refused:
            rb.input_events(bad, 1, 1)
        assert refused.value.status_code == 422


def test_a_new_tab_wins_then_the_remembered_one(state):
    tabs = [{"id": "a"}, {"id": "b"}, {"id": "popup"}]
    assert rb.pick_target(tabs, known={"a", "b"}) == {"id": "popup"}
    (state / "tab.json").write_text(json.dumps({"target": "b"}))
    assert rb.pick_target(tabs, known={"a", "b", "popup"}) == {"id": "b"}
    assert rb.pick_target(tabs) == {"id": "b"}
    (state / "tab.json").write_text(json.dumps({"target": "closed"}))
    assert rb.pick_target(tabs) == {"id": "a"}
    assert rb.pick_target([]) is None


@pytest.mark.browser
async def test_two_fingers_zoom_the_picture_and_a_tap_still_lands(state, tmp_path):
    """#6408: the Android app's web view has no pinch zoom of its own."""
    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    (state / "login.json").write_text(json.dumps({"owner": "k", "until": time.time() + 600}))
    sent = []

    async with _live_server(_web_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context(viewport={"width": 390, "height": 780}, has_touch=True)
        page = await context.new_page()
        painter = await context.new_page()
        await painter.set_viewport_size({"width": 1400, "height": 900})
        await painter.set_content("<center><h1>Sign in</h1><input placeholder='Email'>")
        jpeg = await painter.screenshot(type="jpeg")
        await painter.close()
        frame = (
            b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpeg)
            + jpeg
            + b"\r\n--frame\r\n"
        )
        await page.route("**/browser/stream?*", lambda r: r.fulfill(body=frame))

        async def took(route):
            sent.append(route.request.post_data_json)
            await route.fulfill(json={"ok": True})

        await page.route("**/browser/input", took)
        await page.goto(f"{base_url}/browser")
        await wait_until(
            page,
            "the picture came",
            "() => document.getElementById('browser-screen').naturalWidth === 1400",
        )
        # The top bar fills late, which would move the picture under the fingers.
        await page.add_style_tag(content="header.topbar { display: none }")
        image = page.locator("#browser-screen")
        view = page.locator(".browser-view")
        buttons = await page.locator(".browser-bar").bounding_box()
        fitted = await image.bounding_box()
        window = await view.bounding_box()
        session = await context.new_cdp_session(page)
        y = fitted["y"] + 100

        async def fingers(kind, *points):
            await session.send(
                "Input.dispatchTouchEvent",
                {
                    "type": kind,
                    "touchPoints": [{"x": x, "y": at, "id": i} for i, (x, at) in enumerate(points)],
                },
            )

        await fingers("touchStart", (150, y))
        await fingers("touchStart", (150, y), (250, y))
        await fingers("touchMove", (50, y), (350, y))
        zoomed = await image.bounding_box()
        await fingers("touchEnd")
        assert abs(zoomed["width"] - 3 * fitted["width"]) < 3
        # The point between the fingers stayed there sideways, and still shows: the box grows
        # downwards as the picture does, so its height may leave nothing to scroll.
        assert (
            abs((200 - zoomed["x"]) / zoomed["width"] - (200 - fitted["x"]) / fitted["width"])
            < 0.01
        )
        grown = await view.bounding_box()
        assert window["height"] < grown["height"] <= 0.75 * 780 + 1
        point = zoomed["y"] + (y - fitted["y"]) / fitted["height"] * zoomed["height"]
        assert grown["y"] <= point <= grown["y"] + grown["height"]
        assert grown["width"] == window["width"]
        assert await page.locator(".browser-bar").bounding_box() == buttons
        assert sent == []  # a pinch is no tap

        # One finger moves the zoomed picture, and is no tap either.
        await fingers("touchStart", (300, y))
        for x in (260, 200, 140):
            await fingers("touchMove", (x, y))
        await fingers("touchEnd")
        await wait_until(
            page,
            "the picture moved with the finger",
            "() => document.getElementById('browser-screen').getBoundingClientRect().x"
            f" < {zoomed['x'] - 50}",
        )
        assert sent == []

        # A tap lands on what is under it, zoomed or not.
        async def tap_lands():
            async with page.expect_response("**/browser/input"):
                await page.touchscreen.tap(200, y)
            box = await image.bounding_box()
            tap = sent.pop()
            assert tap["kind"] == "click"
            assert abs(tap["x"] - (200 - box["x"]) / box["width"]) < 0.01
            assert abs(tap["y"] - (y - box["y"]) / box["height"]) < 0.01

        # A tap while the picture still glides only stops it.
        await page.evaluate(
            """async () => {
              const view = document.querySelector('.browser-view');
              for (let still = 0, was = -1; still < 10;) {
                await new Promise(requestAnimationFrame);
                still = view.scrollLeft === was ? still + 1 : 0;
                was = view.scrollLeft;
              }
            }"""
        )
        await tap_lands()

        await fingers("touchStart", (50, y), (350, y))
        await fingers("touchMove", (190, y), (210, y))
        await fingers("touchEnd")
        assert await image.bounding_box() == fitted
        await tap_lands()

        # On a phone held sideways the page is taller than the screen: a finger on the
        # fitted picture scrolls the page.
        await page.set_viewport_size({"width": 800, "height": 360})
        await fingers("touchStart", (400, 320))
        for at in (280, 220, 160):
            await fingers("touchMove", (400, at))
        await fingers("touchEnd")
        await wait_until(page, "the page scrolled", "() => window.scrollY > 50")
        assert sent == []
        await browser.close()
