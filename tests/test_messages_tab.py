"""The front page's Messages tab (#6480): conversations of no Work, the owner's own reply, and
an agent asked about them without a ticket. Everyone and everything said here is made up."""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from message_program import made_up
from test_work_drafts import (  # noqa: F401
    THREAD,
    _event,
    _link,
    _tend,
    _told,
    deck,
    program,
)
from test_work_threads import ISSUE, OWNER, PRESS
from test_work_ui import WORK, _client

from agentdeck.web import routes_messages, routes_sse
from agentdeck.web.routes_works import chat_work_events
from agentdeck.work import WorkRef
from agentdeck.work_overview import work_href
from agentdeck.work_threads import PLACE, follow_once

TAB = "/partials/messages"
LUNCH = "spaces/shop/threads/lunch"


def _at(place: str) -> str:
    return work_href(PLACE + place) + "/threads"


def _tab(client, **params) -> str:
    got = client.get(TAB, params=params, headers=OWNER)
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    return got.text


def _all(html: str) -> list[str]:
    return re.findall(r'data-work-id="([^"]*)"', html)


def _rows(html: str) -> list[str]:
    """Without those a Work has (#6642), as the fixture's thread is in one."""
    each = re.findall(r"<article.*?</article>", html, re.S)
    return [id for one in each if "ms-work" not in one for id in _all(one)]


def _reply(client, place: str, text: str, id: str = "", seen: str = ""):
    html = client.get("/partials" + _at(place), params={"open": place}, headers=OWNER).text
    seen = seen or re.search(r'name="seen" value="([^"]*)"', html)[1]
    data = {"place": place, "text": text, "seen": seen, "id": id or str(uuid.uuid4())}
    got = client.post(_at(place) + "/reply", data={**data, "open": place}, headers=PRESS)
    assert got.status_code == 200
    return got.text


def test_the_tab_lists_conversations_with_people(deck, program):  # noqa: F811
    """What Works have is there too (#6642), with the Work's name and its own emoji."""
    client, db = _client(deck), deck.state.db
    program.place("dm", "Maija Example", "Slack", "DIRECT_MESSAGE")
    program.say("dm", "Maija Example", "Are you in today?", ago=5)
    program.place("alerts", "Alerts")
    program.say("alerts", "Alarm", "Disk is full", ago=2, bot=True)
    program.place(LUNCH, "Shop team")
    program.say(LUNCH, "Liisa Model", "Lunch at 11:30?", ago=30)
    html = _tab(client)
    assert _all(html) == ["place:dm", f"place:{LUNCH}", f"place:{THREAD}"]
    assert _rows(html) == ["place:dm", f"place:{LUNCH}"] and "data-ms-mark>" not in html
    assert "Are you in today?" in html and html.count("In Work: ") == 1
    # One of two Works names the later, and has its emoji.
    shop = WorkRef("example/shop", 8)
    _link(deck, LUNCH)
    _link(deck, LUNCH, shop)
    marks = db.work_emojis([shop.work_id], [shop.work_id], give=True)
    html = _tab(client)
    assert _rows(html) == ["place:dm"] and "In Work: example/shop#8" in html
    assert re.findall(r"data-ms-mark>([^<]*)<", html) == [marks[shop.work_id]]
    # Done before it was connected does not hide it, nor does the owner's own last word.
    db.handle_place(LUNCH, "2999-01-01T00:00:00+00:00")
    program.say(LUNCH, "me", "Yes")
    assert f"place:{LUNCH}" in _all(_tab(client))
    # Its page answers it and leads to the Work; Done and asking another agent are for the rest.
    page = "/partials" + _at(LUNCH)
    shown = client.get(page, params={"open": LUNCH}, headers=OWNER).text
    agent = client.get(page + "/agent", headers=OWNER).text
    assert 'name="text"' in shown and "/handled" not in shown
    assert work_href(shop.work_id) in agent and "ms-held" in agent
    assert "/handled" in client.get("/partials" + _at("dm"), headers=OWNER).text


def test_only_the_owner_reads_the_tab(deck, program):  # noqa: F811
    client = _client(deck)
    program.place(LUNCH, "Shop team")
    program.say(LUNCH, "Liisa Model", "Lunch at 11:30?")
    other = {"tailscale-user-login": "someone@example.com"}
    for headers in ({}, other):
        assert client.get(TAB, headers=headers).status_code == 403
        assert client.get("/partials" + _at(LUNCH), headers=headers).status_code == 403
        for press in ("reply", "handled"):
            got = client.post(
                f"{_at(LUNCH)}/{press}",
                data={"place": LUNCH, "text": "Yes", "id": str(uuid.uuid4())},
                headers={**headers, "origin": "http://testserver"},
            )
            assert got.status_code == 403
    assert client.post(_at(LUNCH) + "/reply", data={}, headers=OWNER).status_code == 403
    assert "Liisa" not in client.get(work_href(PLACE + LUNCH)).text and program.given == []
    deck.state.config.messages.socket = ""
    assert client.get(TAB, headers=OWNER).status_code == 404


def test_paging_goes_past_what_does_not_show(deck, program):  # noqa: F811
    """Handled ones fill the first pages, and two share the time where a page ends."""
    client = _client(deck)
    for n in range(130):
        program.place(f"t{n}", "Shop team")
        program.say(f"t{n}", "Maija Example", f"Question {n}", ago=n)
    program.messages[60]["created"] = program.messages[61]["created"]
    for n in range(70):
        deck.state.db.handle_place(f"t{n}", program._in(f"t{n}")[-1]["created"])
    first = _tab(client)
    assert _rows(first)[0] == "place:t70" and "Show older" in first
    every = _tab(client, pages=3)
    assert _rows(every) == [f"place:t{n}" for n in range(70, 130)]
    assert "Show older" not in every


def test_done_hides_it_until_someone_writes_again(deck, program):  # noqa: F811
    client = _client(deck)
    program.place(LUNCH, "Shop team")
    program.say(LUNCH, "Liisa Model", "Lunch at 11:30?", ago=60)
    shown = program._in(LUNCH)[-1]["created"]

    def done(up_to: str) -> None:
        got = client.post(
            _at(LUNCH) + "/handled", data={"place": LUNCH, "up_to": up_to}, headers=PRESS
        )
        assert got.status_code == 204

    program.say(LUNCH, "Liisa Model", "Or 12?", ago=50)  # came while the page was open
    done(shown)
    assert _rows(_tab(client)) == [f"place:{LUNCH}"]
    done(program._in(LUNCH)[-1]["created"])
    assert _rows(_tab(client)) == []
    done(shown)  # an older page does not bring it back
    assert _rows(_tab(client)) == []
    program.say(LUNCH, "Liisa Model", "So, 12?")
    assert _rows(_tab(client)) == [f"place:{LUNCH}"]


def test_the_owner_answers_by_themself(deck, program):  # noqa: F811
    client = _client(deck)
    program.place(LUNCH, "Shop team")
    program.say(LUNCH, "Liisa Model", "Lunch at 11:30?", ago=60)
    id = str(uuid.uuid4())
    html = _reply(client, LUNCH, "Yes\r\nsee you", id)
    assert "Your message" in html and "sending…" in html
    seen = program.given[0]["seen"]
    _reply(client, LUNCH, "Yes\r\nsee you", id, seen)  # pressed twice
    assert [(g["id"], g["text"]) for g in program.given] == [(id, "Yes\nsee you")]
    assert "Another message waits" in _reply(client, LUNCH, "Once more", seen=seen)
    program.arrive(id)
    _tend(deck)
    program.say(LUNCH, "Liisa Model", "Great")
    _tend(deck)
    assert _told(deck) == []  # no agent wrote it, so none is told
    page = client.get("/partials" + _at(LUNCH), params={"open": LUNCH}, headers=OWNER).text
    assert "sending…" not in page and 'name="text"' in page


def test_an_own_reply_that_came_too_late_keeps_its_words(deck, program):  # noqa: F811
    client = _client(deck)
    program.place(LUNCH, "Shop team")
    program.say(LUNCH, "Liisa Model", "Lunch at 11:30?", ago=60)
    old = program._in(LUNCH)[-1]["id"]
    program.say(LUNCH, "Liisa Model", "No, tomorrow")
    html = _reply(client, LUNCH, "Yes", seen=old)
    assert "Your message" in html and "not sent" in html.lower() and ">Yes</textarea>" in html
    assert program.replies == {} and _rows(_tab(client)) == [f"place:{LUNCH}"]


def test_the_owner_answers_on_a_works_page_too(deck, program):  # noqa: F811
    client = _client(deck)
    base = work_href(WORK.work_id) + "/threads"
    place = "spaces/a/threads/1"
    data = {"place": place, "text": "On it", "id": str(uuid.uuid4())}
    data["seen"] = program._in(place)[-1]["id"]
    assert "sending…" in client.post(base + "/reply", data=data, headers=PRESS).text
    other = {**data, "place": "elsewhere", "id": str(uuid.uuid4())}
    assert "Nothing was sent" in client.post(base + "/reply", data=other, headers=PRESS).text
    assert len(program.given) == 1


@pytest.mark.browser
@pytest.mark.parametrize("width", [390, 1500])
async def test_the_tab_in_a_browser(deck, program, width):  # noqa: F811
    """It opens in place, takes a new message in, and opens a conversation in the Work's view,
    where half-written words stay through a redraw."""
    from conftest import async_playwright
    from playwright.async_api import expect
    from test_web import _live_server

    from agentdeck.services_link import MESSAGES

    made_up(program, ISSUE)
    await follow_once(str(program.socket), deck.state.db, hold=0)
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async def arrives(place: str, text: str) -> None:
        program.say(place, "Liisa Model", text)
        await follow_once(str(program.socket), deck.state.db, hold=0)
        deck.state.app_state.bus.publish(MESSAGES)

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
        reads: list[str] = []
        page.on("request", lambda r: reads.append(r.url) if TAB in r.url else None)

        async def shot(name: str) -> None:
            if shots:
                await page.screenshot(path=f"{shots}/messages-{name}-{width}.png")

        await page.goto(base + "/")
        await page.wait_for_timeout(500)
        assert reads == []  # nothing private is read before it is asked for
        tab = page.locator("#front-messages")
        await expect(tab).to_be_hidden()  # nor does its "Reading…" show under another chip
        await page.locator('[data-ch-pick="messages"]').click()
        rows = page.locator("#front-messages .ch-row:not(:has(.ms-work))")
        await expect(rows).to_have_count(2)
        await expect(page.locator("#front-chats")).to_be_hidden()
        await shot("tab")
        # One a Work has opens the conversation, not the agent's chat over it (#6642).
        await page.locator("#front-messages .ch-row:has(.ms-work) a").first.click()
        await expect(page.locator("#work-people-list textarea")).to_be_visible()
        await expect(page.locator(".ms-held a")).to_be_visible()
        await expect(page.locator(".ms-page .wt-connect")).to_be_hidden()
        await expect(page.locator(".ms-agent form").first).to_be_hidden()
        await shot("work")
        await page.go_back()
        await page.locator('[data-ch-pick="all"]').click()
        await expect(page.locator("#front-chats")).to_be_visible()
        await expect(tab).to_be_hidden()
        await shot("left")
        # Its own address, as "Done" and the back arrow open it (#6498).
        await page.goto("about:blank")
        await page.goto(base + "/#messages")
        await expect(rows).to_have_count(2)
        await arrives(LUNCH, "Or at 12?")
        await expect(rows.first).to_contain_text("Or at 12?")
        await rows.first.locator("a").click()
        view = page.locator("#work-people-list")
        await expect(view).to_contain_text("Lunch at 11:30?")
        box = view.locator("textarea")
        await box.fill("Twelve is")
        await box.focus()
        await arrives(LUNCH, "Hello?")
        await expect(view).to_contain_text("Hello?")
        await expect(box).to_have_value("Twelve is")
        await shot("conversation")
        # The program goes away: Send says so in sight, and the words stay.
        program.__exit__()
        await view.get_by_role("button", name="Send").click()
        away = page.locator("#work-people-note")
        await expect(away).to_contain_text("Nothing was sent.")
        await expect(away).to_be_in_viewport()
        await expect(box).to_have_value("Twelve is")
        await expect(view).to_contain_text("Hello?")
        await shot("away")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert faults == []
        await browser.close()
    await asyncio.sleep(0)


def _asks(app, query: str = "", turns: int = 1):
    """A browser's request for a stream, gone after ``turns`` looks."""
    request = Request({"type": "http", "app": app, "query_string": query.encode(), "headers": []})
    request.is_disconnected = AsyncMock(side_effect=[False] * turns + [True])
    return request


@pytest.mark.parametrize("beside_chat", [False, True])
@pytest.mark.parametrize(
    "case", ["came_before_the_stream", "nothing_came", "came_after", "names_no_state"]
)
async def test_a_page_hears_of_a_message_since_it_was_drawn(
    deck,  # noqa: F811
    program,  # noqa: F811
    monkeypatch,
    beside_chat,
    case,
):
    """Also one from before its stream opened, or while its tab was hidden (#7044)."""
    monkeypatch.setattr(routes_messages, "HEARTBEAT_S", 0.01)
    db, id = deck.state.db, PLACE + LUNCH
    program.place(LUNCH, "Shop team")

    async def comes():
        program.say(LUNCH, "Liisa Model", "Lunch at 11:30?")
        await follow_once(str(program.socket), db, hold=0)
        deck.state.app_state.bus.publish("work_inputs")

    page = _client(deck).get(work_href(id)).text
    sig = re.search(rf'sse-connect="/events{re.escape(work_href(id))}\?sig=(\w+)"', page)[1]
    if case == "came_before_the_stream":
        await comes()
    elif case == "names_no_state":
        sig = ""
    request = _asks(deck, turns=3)
    if beside_chat:
        stream = chat_work_events(request, id, sig)
    else:
        stream = (await routes_messages.ticketless_stream(request, LUNCH, sig=sig)).body_iterator
    told = [await anext(stream)]
    if case == "came_after":
        assert told == [": ping\n\n"]
        await comes()
    told += [event async for event in stream]
    assert sum("event: work-people" in one for one in told) == (case != "nothing_came")


@pytest.mark.parametrize("set_up", [True, False])
async def test_the_front_page_hears_where_the_messages_are_on_connect(deck, set_up):  # noqa: F811
    """What came while the tab was hidden shows when it is opened again (#7044)."""
    if not set_up:
        deck.state.config.messages.socket = ""
    stream = routes_sse._stream(_asks(deck, "view=works-chats", turns=0))
    told = [event async for event in stream]
    assert sum(one.startswith("event: front-messages") for one in told) == set_up
