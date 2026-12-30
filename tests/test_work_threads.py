"""A Work's conversations with people (#6471): the links, and the page that shows them.
Everyone and everything said here is made up."""

from __future__ import annotations

import asyncio
import logging
import os
import re

import pytest
from message_program import MessageProgram, made_up
from test_work_ui import WORK, _add, _app, _client

from agentdeck.work import WorkRef
from agentdeck.work_overview import work_href
from agentdeck.work_threads import ThreadLink, Unavailable, follow, follow_once, named_works

ISSUE = "https://github.com/eerovil/agentdeck/issues/2147"
OTHER = WorkRef("example/shop", 7)
OWNER = {"tailscale-user-login": "owner@example.com"}
PAGE = work_href(WORK.work_id) + "/threads"
REACTIONS = [{"emoji": "👍", "count": 2}, {"emoji": ":<b>:", "count": 1}]
PRESS = {**OWNER, "origin": "http://testserver"}


@pytest.fixture
def program(tmp_path):
    with MessageProgram(tmp_path / "read.sock") as running:
        yield running


@pytest.fixture
def deck(tmp_path, program):
    app = _app(tmp_path)
    app.state.config.messages.socket = str(program.socket)
    _add(app, "claude_code:test:worker", WORK, title="Worker chat")
    return app


def _follow(program, app) -> bool:
    return asyncio.run(follow_once(str(program.socket), app.state.db, hold=0))


def _places(app, work=WORK) -> list[str]:
    return [link.place for link in app.state.db.work_threads(work.work_id)]


def test_an_issue_address_names_its_work():
    assert named_works(
        f"{ISSUE}. See ({ISSUE}#issuecomment-5) and here (https://github.com/Example/Shop/issues/7)"
    ) == [WORK.work_id, WorkRef("Example/Shop", 7).work_id]
    for text in (
        "#2147",
        "https://github.com/eerovil/agentdeck/pull/2147",
        f"{ISSUE}x",
        "https://example.com/?to=https://github.com/a/b/issues/",
        "https://github.com/a/issues/1",
        "https://evil.example/https://github.com/a/b/issues/1",
    ):
        assert named_works(text) == [], text


def test_a_message_with_the_issues_address_connects_its_thread(deck, program):
    thread = program.place("spaces/a/threads/1", "Shop team")
    program.say(thread, "Maija Example", "It is slow")
    assert not _follow(program, deck) and _places(deck) == []
    program.say(thread, "Maija Example", f"See the issue ({ISSUE})")
    dm = program.place("dm", "Teppo Sample", "Slack", "DIRECT_MESSAGE")
    program.say(dm, "Teppo Sample", f"{ISSUE} and https://github.com/example/shop/issues/7")
    assert _follow(program, deck)
    # Several threads of one Work, and several Works of one thread.
    assert sorted(_places(deck)) == ["dm", thread] and _places(deck, OTHER) == ["dm"]
    assert not _follow(program, deck)  # nothing new
    # Another message file starts from its beginning and doubles nothing.
    program.file = "put-back"
    _follow(program, deck)
    assert sorted(_places(deck)) == ["dm", thread]


def test_a_removed_link_stays_removed_until_the_owner_connects_it(deck, program):
    thread = program.place("spaces/a/threads/1", "Shop team")
    program.say(thread, "Maija Example", ISSUE)
    _follow(program, deck)
    client = _client(deck)
    gone = client.post(PAGE, data={"action": "disconnect", "place": thread}, headers=PRESS)
    assert gone.status_code == 200 and "Shop team" not in gone.text
    program.say(thread, "Maija Example", ISSUE)
    assert not _follow(program, deck) and _places(deck) == []
    back = client.post(PAGE, data={"action": "connect", "place": thread}, headers=PRESS)
    assert "Shop team" in back.text and _places(deck) == [thread]
    missing = client.post(PAGE, data={"action": "connect", "place": "nope"}, headers=PRESS)
    assert "not kept any more" in missing.text and _places(deck) == [thread]


def test_a_new_message_in_a_linked_thread_moves_the_pages_mark(deck, program):
    db, linked = deck.state.db, program.place("spaces/a/threads/1", "Shop team")
    other = program.place("spaces/a/threads/2", "Shop team")
    program.say(linked, "Maija Example", ISSUE)
    _follow(program, deck)
    before = db.work_threads_mark(WORK.work_id)
    program.say(other, "Liisa Model", "Lunch?")
    assert not _follow(program, deck) and db.work_threads_mark(WORK.work_id) == before
    program.say(linked, "Teppo Sample", "Me too")
    assert _follow(program, deck) and db.work_threads_mark(WORK.work_id) > before


def test_the_owner_sees_the_threads_newest_first_and_opens_one(deck, program):
    old = program.place("spaces/a/threads/1", "Shop team")
    program.say(old, "Maija Example", f"<b>Slow</b> {ISSUE}", ago=60)
    mail = program.place("mail/1", "Order emails", "Gmail", "MAIL")
    program.say(mail, "Support Example", ISSUE, ago=50)
    program.say(mail, "me", "Thank you", ago=5, reactions=REACTIONS)
    _follow(program, deck)
    client = _client(deck)
    page = client.get("/partials" + PAGE, headers=OWNER)
    assert page.headers["cache-control"] == "no-store"
    assert re.findall(r"<b>(Order emails|Shop team)", page.text) == ["Order emails", "Shop team"]
    assert "You: Thank you" in page.text and "&lt;b&gt;Slow" in page.text
    assert "Support Example" not in page.text  # only the newest until it is opened
    shown = client.get("/partials" + PAGE + "/read", params={"place": mail}, headers=OWNER).text
    assert "Support Example" in shown and f'href="{ISSUE}"' in shown
    # What people reacted with (#6653), only on the message that has any.
    assert "<span>👍 2</span><span>:&lt;b&gt;:</span>" in shown
    assert shown.count("wt-reactions") == 1
    assert 'href="https://chat.example/mail/1"' in shown and "inbox.example" not in shown
    # A list read again keeps what was open filled.
    again = client.get("/partials" + PAGE, params={"open": mail}, headers=OWNER).text
    assert "Support Example" in again and again.count("data-filled>") <= 1
    loose = program.place("spaces/a/threads/3", "Shop team")
    program.say(loose, "Liisa Model", "Lunch?")
    unlinked = client.get("/partials" + PAGE + "/read", params={"place": loose}, headers=OWNER)
    assert unlinked.status_code == 404 and "Lunch" not in unlinked.text
    found = client.post(PAGE + "/find", data={"words": "lunch"}, headers=PRESS).text
    assert "Liisa Model" in found and "Support" not in found


def test_only_the_owner_may_read_or_press(deck, program):
    thread = program.place("spaces/a/threads/1", "Shop team")
    program.say(thread, "Maija Example", ISSUE)
    _follow(program, deck)
    client = _client(deck)
    press = {"action": "disconnect", "place": thread}

    def refused() -> None:
        for login in (
            {},
            {"tailscale-user-login": "guest@example.com"},
            [("tailscale-user-login", "owner@example.com")] * 2,
        ):
            for path in ("", "/read?place=" + thread):
                got = client.get("/partials" + PAGE + path, headers=login)
                assert got.status_code == 403 and "Maija" not in got.text, (login, path)
        assert _places(deck) == [thread]

    refused()
    for headers in (
        OWNER,
        {**OWNER, "origin": "https://evil.example"},
        {"origin": "http://testserver"},
    ):
        for path in ("", "/find"):
            assert client.post(PAGE + path, data=press, headers=headers).status_code == 403
    assert _places(deck) == [thread]
    deck.state.config.server.bind = "0.0.0.0"  # anyone could write the login themselves
    assert client.get("/partials" + PAGE, headers=OWNER).status_code == 403


def test_what_cannot_be_read_is_said(deck, program):
    thread = program.place("dm", "Teppo Sample", "Slack", "DIRECT_MESSAGE")
    program.say(thread, "Teppo Sample", ISSUE)
    _follow(program, deck)
    client = _client(deck)
    program.states.update({"Slack": "signed-out", "Gmail": "failing"})
    page = client.get("/partials" + PAGE, headers=OWNER).text
    assert "Slack: sign-in has ended" in page and "Gmail" not in page
    program.expire(thread)
    page = client.get("/partials" + PAGE, headers=OWNER).text
    assert "older than what is kept here" in page and "https://chat.example/dm" in page
    program.__exit__()
    page = client.get("/partials" + PAGE, headers=OWNER).text
    assert "Messages unavailable" in page and "chat.example" not in page
    assert f'hx-get="/partials{PAGE}" hx-trigger="load delay:30s"' in page  # until it is back
    deck.state.config.messages.socket = ""
    assert client.get("/partials" + PAGE, headers=OWNER).status_code == 404


def test_the_work_page_holds_no_message_and_none_is_stored(deck, program, caplog):
    caplog.set_level(logging.DEBUG)
    thread = program.place("spaces/a/threads/1", "Secret title")
    program.say(thread, "Maija Example", f"Secret words {ISSUE}")
    _follow(program, deck)
    client = _client(deck)
    assert "Secret words" in client.get("/partials" + PAGE, headers=OWNER).text
    client.post(PAGE + "/find", data={"words": "maija"}, headers=PRESS)
    html = client.get(work_href(WORK.work_id), headers=OWNER).text
    assert 'id="work-people-list"' in html and "sse:work-people" in html
    for text in (html, caplog.text, "\n".join(deck.state.db._conn.iterdump())):
        assert not re.search("Secret title|Secret words|maija|http://messages", text, re.IGNORECASE)
    deck.state.config.messages.socket = ""
    assert "work-people-list" not in client.get(work_href(WORK.work_id)).text


async def test_following_goes_on_after_the_program_was_away(deck, program, monkeypatch):
    from agentdeck import work_threads

    monkeypatch.setattr(work_threads, "RETRY_S", 0.01)
    thread = program.place("spaces/a/threads/1", "Shop team")
    program.say(thread, "Maija Example", ISSUE)
    program.__exit__()
    with pytest.raises(Unavailable):
        await follow_once(str(program.socket), deck.state.db, hold=0)
    moved = asyncio.Event()
    async def tend() -> bool:
        return False

    task = asyncio.create_task(follow(str(program.socket), deck.state.db, moved.set, tend))
    await asyncio.sleep(0.03)
    assert not moved.is_set()
    program.__enter__()
    async with asyncio.timeout(5):
        await moved.wait()
    task.cancel()
    assert deck.state.db.work_threads(WORK.work_id) == [
        ThreadLink(WORK.work_id, thread, "Google Chat", "https://chat.example/spaces/a", "address")
    ]


@pytest.mark.browser
@pytest.mark.parametrize("width", [390, 1100])
async def test_a_new_message_leaves_the_opened_thread_open(deck, program, width):
    """The page reads the threads by itself, opens one in place, and takes a new message in
    without shutting it. The owner finds and connects a thread, and disconnects one."""
    from conftest import async_playwright
    from playwright.async_api import expect
    from test_web import _live_server

    from agentdeck.web.work_view import WORK_INPUTS_TOPIC

    made_up(program, ISSUE)
    await follow_once(str(program.socket), deck.state.db, hold=0)
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(deck) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 844},
            service_workers="block",
            extra_http_headers=OWNER,
        )
        page.set_default_timeout(8000)
        faults: list[str] = []
        page.on("pageerror", lambda error: faults.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())

        async def shot(name: str) -> None:
            if shots:
                await page.screenshot(path=f"{shots}/{name}-{width}.png", full_page=True)

        # On a phone the chat is docked over its Work; `#work` shows the Work above it.
        await page.goto(base + work_href(WORK.work_id) + "#work")
        rows = page.locator("#work-people-list .wt-row")
        await rows.nth(1).wait_for()
        assert await rows.count() == 2
        await shot("list")
        first = rows.first
        await first.locator("summary").click()
        await first.locator(".wt-messages li").nth(3).wait_for()
        await shot("open")

        program.say("spaces/shop/threads/late", "Teppo Sample", "Ten minutes is fine")
        assert await follow_once(str(program.socket), deck.state.db, hold=0)
        deck.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
        await first.get_by_text("Ten minutes is fine").nth(1).wait_for()
        assert await first.evaluate("row => row.open")
        assert await first.locator(".wt-messages li").count() == 5

        fold = page.locator(".wt-connect")
        await fold.locator("summary").click()
        await fold.get_by_text("Lunch at 11:30?").wait_for()
        await fold.locator("input").fill("sending queue")
        await fold.get_by_role("button", name="Find").click()
        await expect(fold.locator(".wt-found")).to_have_count(1)
        await shot("find")
        await fold.get_by_role("button", name="Connect", exact=True).click()
        await expect(rows).to_have_count(3)
        assert await rows.first.evaluate("row => row.open")
        await rows.first.get_by_role("button", name="Disconnect").click()
        await expect(rows).to_have_count(2)
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # The message program goes away and comes back: the page recovers with no new message.
        async def sooner(route) -> None:
            answer = await route.fetch()
            await route.fulfill(
                response=answer, body=(await answer.text()).replace("delay:30s", "delay:300ms")
            )

        await page.route("**/threads", sooner)
        program.__exit__()
        deck.state.db.connect_thread(
            ThreadLink(WORK.work_id, "spaces/shop/threads/lunch", "Google Chat", None, "owner")
        )
        deck.state.app_state.bus.publish(WORK_INPUTS_TOPIC)
        await page.locator("#work-people-note").get_by_text("Messages unavailable").wait_for()
        await expect(rows).to_have_count(2)  # what was shown stays
        program.__enter__()
        await expect(rows).to_have_count(3)
        await expect(page.locator("#work-people-note")).to_be_empty()

        await page.locator(".wt-agent").click()
        if width < 1000:
            await page.locator(".session-layout[data-dock=full]").wait_for()
        await page.locator('.session-detail[data-session-key="claude_code:test:worker"]').wait_for()
        assert faults == []
        await browser.close()
