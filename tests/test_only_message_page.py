"""What only the message program's own page had (#6532): read marks, the owner's private mail,
pictures and faces, a conversation's client, another try of a failed send, and a search over
everything. Everyone and everything said here is made up."""

from __future__ import annotations

import base64
import logging
import re

import pytest
from message_program import PRIVATE
from test_messages_tab import LUNCH, TAB, _all, _at, _reply, _rows, _tab
from test_work_drafts import (  # noqa: F401
    CHAT,
    THREAD,
    _leave,
    _link,
    _page,
    _state,
    _tend,
    deck,
    program,
)
from test_work_threads import ISSUE, OWNER, PAGE, PRESS
from test_work_ui import _client

from agentdeck.web import routes_messages, routes_work_threads

DENTIST = "gmail-own@home.example/1"
PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


@pytest.fixture
def private(deck, program):  # noqa: F811
    program.states[PRIVATE] = "ok"
    program.place(DENTIST, "Your appointment", PRIVATE, "MAIL", to=["Dentist"], cc=[])
    program.say(DENTIST, "Dentist Example", f"Thursday at nine, see {ISSUE}", ago=5)
    program.place(LUNCH, "Shop team")
    program.say(LUNCH, "Liisa Model", "Lunch at 11:30?", ago=60)
    return deck


def _find(client, **form) -> str:
    got = client.post(TAB, data=form, headers=PRESS)
    assert got.status_code == 200 and got.headers["cache-control"] == "no-store"
    return got.text


def test_private_mail_has_a_list_of_its_own_and_is_answered_and_closed(private, program):  # noqa: F811
    client = _client(private)
    work = _tab(client)
    assert _rows(work) == [f"place:{LUNCH}"] and "appointment" not in work
    assert "Private" in work and "Private <span" in work
    assert _rows(_find(client, box="private")) == [f"place:{DENTIST}"]
    assert "Thursday at nine" in _reply(client, DENTIST, "See you on Thursday")
    [given] = program.given
    program.arrive(given["id"])
    _tend(private)
    # The conversation has the words now, and this deck does not (#6532).
    assert "See you" not in "\n".join(private.state.db._conn.iterdump())
    page = client.get("/partials" + _at(DENTIST), params={"open": DENTIST}, headers=OWNER).text
    assert "See you on Thursday" in page and "wt-private" in page and "Client:" not in page
    done = {"place": DENTIST, "up_to": program._in(DENTIST)[-1]["created"]}
    assert client.post(_at(DENTIST) + "/handled", data=done, headers=PRESS).status_code == 204
    assert _rows(_find(client, box="private")) == []


def test_a_failed_answer_to_private_mail_is_followed_and_tried_again(private, program):  # noqa: F811
    client = _client(private)
    _reply(client, DENTIST, "See you on Thursday")
    [given] = program.given
    program.replies[given["id"]].update(state="refused", reason="Signed out")
    _tend(private)
    assert _state(private) == "refused"
    data = {"draft": given["id"], "revision": "1", "action": "again", "open": DENTIST}
    assert "sending…" in client.post(_at(DENTIST) + "/draft", data=data, headers=PRESS).text
    program.arrive(given["id"])
    _tend(private)
    assert _state(private) == "sent"


def test_an_answer_to_private_mail_that_came_too_late_is_sent_from_the_page(private, program):  # noqa: F811
    client = _client(private)
    old = program._in(DENTIST)[-1]["id"]
    program.say(DENTIST, "Dentist Example", "Or at ten?")
    page = _reply(client, DENTIST, "Ten is good", seen=old)
    assert _state(private) == "waiting" and program.replies == {}
    fields = dict(re.findall(r'name="(draft|revision|seen)" value="([^"]*)"', page))
    data = {**fields, "action": "send", "text": "Ten is good", "open": DENTIST}
    client.post(_at(DENTIST) + "/draft", data=data, headers=PRESS)
    assert _state(private) == "sending" and len(program.replies) == 1
    program.arrive(fields["draft"])
    _tend(private)
    assert _state(private) == "sent" and program._in(DENTIST)[-1]["text"] == "Ten is good"


def test_only_the_owners_own_login_reaches_any_of_it(private, program):  # noqa: F811
    client, base = _client(private), _at(DENTIST)
    origin = {"origin": "http://testserver"}
    form = {"place": DENTIST, "message": program._in(DENTIST)[-1]["id"], "box": "private"}
    for login in ({}, {"tailscale-user-login": "guest@example.com"}):
        for path in (TAB, base + "/seen", base + "/pictures", base + "/client"):
            got = client.post(path, data=form, headers={**origin, **login})
            assert got.status_code == 403 and "Thursday" not in got.text, (login, path)
        for path in (TAB, "/partials" + base, "/partials" + base + "/read?place=" + DENTIST):
            got = client.get(path, headers=login)
            assert got.status_code == 403 and "Thursday" not in got.text, (login, path)
    twice = [*PRESS.items(), ("tailscale-user-login", OWNER["tailscale-user-login"])]
    assert client.post(TAB, data=form, headers=twice).status_code == 403
    for path in (TAB, base + "/seen", base + "/pictures", base + "/client"):
        assert client.post(path, data=form, headers=OWNER).status_code == 403  # no origin
    # Every press there is on a conversation, so that a new one cannot forget to ask who presses.
    threads = "/works/{work_id:path}/threads"
    ours = [*routes_messages.router.routes, *routes_work_threads.router.routes]
    presses = [r.path for r in ours if r.path.startswith(threads)]
    assert len(presses) > 8
    fields = {**form, "text": "Hello", "id": "0" * 32, "action": "send", "words": "thursday"}
    for path in presses:
        guest = {**origin, "tailscale-user-login": "guest@example.com"}
        got = client.post(path.replace(threads, base), data=fields, headers=guest)
        assert got.status_code == 403 and "Thursday" not in got.text, path
    assert program.pressed == [] and program.given == []


def test_private_mail_is_marked_read_for_its_owner(private, program):  # noqa: F811
    client, last = _client(private), program._in(DENTIST)[-1]["id"]
    form = {"place": DENTIST, "message": last}
    got = client.post(_at(DENTIST) + "/seen", data=form, headers=PRESS)
    assert (got.status_code, got.headers.get("hx-trigger")) == (204, "messages-seen")
    assert "Private <span" not in _tab(client)  # another button's dot is its own (#6622)


def test_private_mail_reaches_no_work_matter_or_agent(private, program):  # noqa: F811
    client, db = _client(private), private.state.db
    private.state.config.messages.clients = {"eerovil": ["*"]}
    _tend(private)  # it names a Work's issue
    assert DENTIST not in set(db.linked_places()) | set(db.places_of_matters())
    found = client.post(PAGE + "/find", data={"words": "thursday"}, headers=PRESS).text
    assert "Dentist" not in found
    client.post(PAGE, data={"action": "connect", "place": DENTIST}, headers=PRESS)
    client.post(_at(LUNCH), data={"action": "connect", "place": DENTIST}, headers=PRESS)
    client.post(_at(DENTIST), data={"action": "connect", "place": LUNCH}, headers=PRESS)
    ask = {"text": "What time?", "repository": "eerovil/agentdeck"}
    assert client.post(_at(DENTIST) + "/ask", data=ask, headers=PRESS).status_code == 404
    client.post(_at(DENTIST) + "/move", data={"work": ISSUE}, headers=PRESS)
    assert _leave(client, place=DENTIST).status_code == 403
    assert client.post(
        f"/api/sessions/{CHAT}/threads", json={"place": DENTIST, "work": ISSUE, "why": "x"}
    ).status_code in (403, 404)
    assert DENTIST not in set(db.linked_places()) | set(db.places_of_matters())
    assert db.open_drafts() == {} and db.matter("matter:1") is None


def test_no_private_word_is_logged(private, program, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    client = _client(private)
    _find(client, box="private", words="thursday")
    _reply(client, DENTIST, "See you on Thursday")
    program.lost = "after"
    client.post(_at(DENTIST) + "/seen", data={"place": DENTIST, "message": "gone"}, headers=PRESS)
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("agentdeck")]
    assert not re.search("(?i)thursday|dentist|appointment|home.example", "\n".join(ours))


def test_what_came_into_sight_is_marked_read(private, program):  # noqa: F811
    client = _client(private)
    program.seen[THREAD] = program._in(THREAD)[-1]["created"]  # its Work's row (#6642)
    assert "ch-unread" in _tab(client)
    page = client.get("/partials" + _at(LUNCH), params={"open": LUNCH}, headers=OWNER).text
    assert 'hx-trigger="intersect once"' in page and program.pressed == []  # not by the read
    form = {"place": LUNCH, "message": program._in(LUNCH)[-1]["id"]}
    got = client.post(_at(LUNCH) + "/seen", data=form, headers=PRESS)
    assert (got.status_code, got.headers["hx-trigger"]) == (204, "messages-seen")
    assert "ch-unread" not in _tab(client)
    again = client.post(_at(LUNCH) + "/seen", data=form, headers=PRESS)
    assert again.status_code == 204 and "hx-trigger" not in again.headers  # nothing to redraw
    elsewhere = {**form, "place": THREAD}
    assert client.post(_at(LUNCH) + "/seen", data=elsewhere, headers=PRESS).status_code == 404
    form = {"place": THREAD, "message": program._in(THREAD)[-1]["id"]}
    assert client.post(PAGE + "/seen", data=form, headers=PRESS).status_code == 204  # a Work's
    program.old = True
    assert client.post(PAGE + "/seen", data=form, headers=PRESS).status_code == 204
    program.__exit__()
    assert client.post(PAGE + "/seen", data=form, headers=PRESS).status_code == 204


def test_a_search_finds_what_is_done_or_in_a_work(private, program):  # noqa: F811
    client = _client(private)
    done = {"place": LUNCH, "up_to": program._in(LUNCH)[-1]["created"]}
    client.post(_at(LUNCH) + "/handled", data=done, headers=PRESS)
    assert _rows(_tab(client)) == []
    assert _rows(_find(client, words="lunch")) == [f"place:{LUNCH}"]
    assert _all(_find(client, words="maija")) == [f"place:{THREAD}"]
    assert _rows(_find(client, words="thursday")) == []
    assert _rows(_find(client, words="thursday", box="private")) == [f"place:{DENTIST}"]
    assert "Nothing found." in _find(client, words="nobody said this")


def test_the_owner_chooses_a_conversations_client(private, program):  # noqa: F811
    client = _client(private)

    def choose(place=LUNCH, **form) -> str:
        data = {"place": place, "open": place, **form}
        got = client.post(_at(place) + "/client", data=data, headers=PRESS)
        failed = "The client was not changed" in got.text
        # The agent's side of the page is read again (its trigger), and only after a change.
        assert got.status_code == 200 and ("hx-trigger" in got.headers) != failed
        assert failed or got.headers["hx-trigger"] == "client-chosen"
        return re.sub(r"\s+", " ", got.text)

    assert "Client: other" in choose(client="other")
    assert "Client: example and other" in choose(client=["example", "other"])
    none = choose()
    assert "Client: none" in none and "Back to the usual" in none
    usual = choose(usual="1", client="other")
    assert "Client: example" in usual and "Back to the usual" not in usual
    assert "The client was not changed" in choose(client="nobody")
    assert "The client was not changed" in choose(DENTIST, client="other")
    assert program.chosen == {"spaces/shop": None}
    program.old = True
    old = client.get("/partials" + _at(LUNCH), params={"open": LUNCH}, headers=OWNER).text
    assert "Client:" not in old and "Lunch at 11:30?" in old


@pytest.mark.parametrize("state", ["refused", "unsure"])
def test_a_failed_message_is_tried_again_once_for_each_press(private, program, state):  # noqa: F811
    client = _client(private)
    _reply(client, LUNCH, "Yes")
    [given] = program.given
    reply = program.replies[given["id"]]
    reply.update(state=state, reason="Signed out")
    _tend(private)

    def press(page: str) -> str:
        fields = dict(re.findall(r'name="(draft|revision)" value="([^"]*)"', page))
        data = {**fields, "action": "again", "open": LUNCH}
        return client.post(_at(LUNCH) + "/draft", data=data, headers=PRESS).text

    first = client.get("/partials" + _at(LUNCH), params={"open": LUNCH}, headers=OWNER).text
    program.lost = "after"  # its answer never comes: asked later, never tried again
    assert "sending…" in press(first)
    program.lost = ""
    reply.update(state="refused", reason="Signed out")  # and it fails again at once
    _tend(private)
    press(first)  # a late second press on the first page
    assert [path for path, _body in program.pressed] == ["/v1/again"]
    page = client.get("/partials" + _at(LUNCH), params={"open": LUNCH}, headers=OWNER).text
    press(page)
    program.arrive(given["id"])
    _tend(private)
    assert _state(private) == "sent" and len(program.given) == 1 and len(program.pressed) == 2
    reply.update(state="sending")


def test_a_program_that_cannot_try_again_leaves_it_failed(private, program):  # noqa: F811
    client = _client(private)
    _leave(client)
    [draft] = private.state.db.open_drafts().values()
    seen = {"draft": draft.id, "revision": "1", "text": "Now?", "seen": draft.seen}
    client.post(PAGE + "/draft", data={**seen, "action": "send"}, headers=PRESS)
    program.replies[draft.id].update(state="refused", reason="Signed out")
    _tend(private)
    program.old = True
    html = client.post(PAGE + "/draft", data={**seen, "action": "again"}, headers=PRESS).text
    assert _state(private) == "refused" and "It cannot be tried here" in html


def test_earlier_text_of_a_mail_is_folded(private, program):  # noqa: F811
    mail = program.place("mail/7", "Tents", "Gmail", "MAIL")
    program.say(mail, "Sari", "It works 👍\n> Does it?\nBye", earlier=[11, 21])
    page = _client(private).get("/partials" + _at(mail), params={"open": mail}, headers=OWNER)
    [inside] = re.findall(r'<details class="wt-earlier">.*?</details>', page.text, re.S)
    assert "Does it?" in inside and "Bye" not in inside and "It works" not in inside


def test_pictures_pass_through_whole(private, program):  # noqa: F811
    client = _client(private)
    program.say(LUNCH, "Liisa Model", "", more=True)
    id = program.messages[-1]["id"]
    program.pictures[id] = [PIXEL]
    got = client.post(_at(LUNCH) + "/pictures", data={"place": LUNCH, "message": id}, headers=PRESS)
    assert got.status_code == 200 and PIXEL in got.content
    assert got.headers["cache-control"] == "no-store" and "boundary=" in got.headers["content-type"]
    none = client.post(
        _at(LUNCH) + "/pictures", data={"place": LUNCH, "message": "m1"}, headers=PRESS
    )
    assert none.status_code == 502 and none.content == b""


def test_a_photo_is_shown_to_its_owner_only(private, program):  # noqa: F811
    client = _client(private)
    program.say(LUNCH, "Alarm", "Disk is full", bot=True)
    id = program._in(LUNCH)[0]["id"]
    address = f"/partials/messages/face?message={id}"
    page = client.get("/partials" + _at(LUNCH), params={"open": LUNCH}, headers=OWNER).text
    assert address in _tab(client) and page.count("wt-face") == 1  # not the bot's
    assert "wt-face" not in client.get("/partials" + _at(DENTIST), headers=OWNER).text
    missing = client.get(address, headers=OWNER)
    assert (missing.status_code, missing.headers["cache-control"]) == (404, "no-store")
    program.faces["Liisa Model"] = PIXEL
    got = client.get(address, headers=OWNER)
    assert got.content == PIXEL and got.headers["cache-control"].startswith("private")
    for login in ({}, {"tailscale-user-login": "guest@example.com"}):
        got = client.get(address, headers=login)
        assert got.status_code == 403 and PIXEL not in got.content
    program.__exit__()
    assert client.get(address, headers=OWNER).status_code == 404


@pytest.mark.browser
async def test_sight_marks_read_and_pictures_open_large(private, program):  # noqa: F811
    from conftest import async_playwright
    from playwright.async_api import expect
    from test_web import _live_server

    program.faces["Liisa Model"] = PIXEL
    missing = program.place("dm-maija", "Maija Example", kind="DIRECT_MESSAGE")
    program.say(missing, "Maija Example", "No photo of me", ago=900)
    program.seen[missing] = "9"
    program.say(LUNCH, "Liisa Model", "Look", more=True)
    program.pictures[program.messages[-1]["id"]] = [PIXEL, PIXEL]
    program.say(LUNCH, "Liisa Model", "A list", more=True)  # a file that is no picture
    async with _live_server(private) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(service_workers="block", extra_http_headers=OWNER)
        page.set_default_timeout(8000)
        faults: list[str] = []
        page.on("pageerror", lambda error: faults.append(str(error)))
        await page.goto(base + "/#messages")
        row = page.locator(f'#front-messages [data-work-id="place:{LUNCH}"]')
        await expect(page.locator("#front-messages .ch-row")).to_have_count(3)  # one a Work's
        # The photo stays where there is one, and the service's sign where there is none.
        await expect(page.locator(".ms-face")).to_have_count(1)
        await expect(row.locator(".ms-face")).to_be_visible()
        await expect(row).to_have_class(re.compile("ch-unread"))
        assert program.pressed == []
        await page.locator("#ms-words").fill("nothing like this")
        await expect(page.locator("#front-messages")).to_contain_text("Nothing found.")
        await page.locator("#ms-words").fill("")
        # Loading the pictures and marking the last message read are independent.
        async with page.expect_response(base + _at(LUNCH) + "/seen"):
            await row.locator("a").click()
        shots = page.locator(".wt-shots img")
        await expect(shots).to_have_count(2)
        lines = page.locator(".wt-attached")
        await expect(lines.nth(0)).to_be_hidden()
        await expect(lines.nth(1)).to_contain_text("open in Google Chat")
        assert [path for path, _ in program.pressed if path == "/v1/seen"]
        await shots.first.click()
        await expect(page.locator(".shots-dialog")).to_be_visible()
        await page.keyboard.press("Escape")
        # Out of sight, a new message is not read.
        await page.evaluate("document.querySelector('.ms-people').style.display = 'none'")
        before = len(program.pressed)
        program.say(LUNCH, "Liisa Model", "Are you there?")
        await page.evaluate("htmx.trigger('#work-people-list', 'sse:work-people')")
        await expect(page.locator("#work-people-list")).to_contain_text("Are you there?")
        await page.wait_for_timeout(300)
        assert len(program.pressed) == before
        # Taller than the screen: read when its end is reached, not when its top shows.
        tall = program.place("spaces/shop/threads/tall", "Shop team")
        for number in range(30):
            program.say(tall, "Liisa Model", f"Line {number}", ago=40 - number)
        await page.goto(base + _at(tall).removesuffix("/threads"))
        last = page.locator(".wt-messages li").last
        await expect(last).to_have_text(re.compile("Line 29"))
        await page.wait_for_timeout(300)
        assert len(program.pressed) == before
        async with page.expect_response(base + _at(tall) + "/seen"):
            await last.scroll_into_view_if_needed()
        assert [(path, body["place"]) for path, body in program.pressed[before:]] == [
            ("/v1/seen", tall)
        ]
        # The agent's side is read again once a client is chosen.
        await page.locator(".wt-client summary").click()
        await page.locator('.wt-client input[value="other"]').check()
        async with page.expect_request(re.compile("/threads/agent$")):
            await page.locator(".wt-client button", has_text="Save").click()
        assert faults == []
        await browser.close()


@pytest.mark.browser
@pytest.mark.parametrize("width", [390, 1500])
async def test_back_from_a_conversation_is_the_tab_as_it_was_left(private, program, width):  # noqa: F811
    """The older pages, the row's place on the screen, the search and Private (#6545)."""
    from conftest import async_playwright
    from playwright.async_api import expect
    from test_web import _live_server

    for n in range(70):
        program.place(f"t{n}", "Shop team")
        program.say(f"t{n}", "Maija Example", f"Question {n}", ago=100 + n)
    phone = width < 1000
    async with _live_server(private) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 844},
            is_mobile=phone,
            has_touch=phone,
            service_workers="block",
            extra_http_headers=OWNER,
        )
        page.set_default_timeout(8000)
        faults: list[str] = []
        page.on("pageerror", lambda error: faults.append(str(error)))
        rows = page.locator('#front-messages .ch-row:not(:has(.ms-work))')
        chip = page.locator('[data-ch-pick="messages"]')

        async def open_and_back(row) -> None:
            await row.locator("a").click()
            await expect(page.locator("#work-people-list textarea")).to_be_visible()
            await expect(page.locator(".work-main.ms-page")).to_have_css(
                "container-type", "inline-size"
            )
            if phone:
                await page.locator("a.back").click()
            else:
                await page.go_back()
            await page.wait_for_url(base + "/")
            await expect(chip).to_have_attribute("aria-pressed", "true")
            await expect(page.locator("#front-chats")).to_be_hidden()

        await page.goto(base + "/")
        await chip.click()
        await expect(rows).to_have_count(58)
        await page.get_by_role("button", name="Show older").last.click()
        await expect(rows).to_have_count(71)
        row = page.locator('#front-messages [data-work-id="place:t65"]')
        await row.scroll_into_view_if_needed()
        top = (await row.bounding_box())["y"]
        await open_and_back(row)
        await expect(rows).to_have_count(71)
        await page.wait_for_timeout(500)
        assert abs((await row.bounding_box())["y"] - top) < 3
        # A search, then the private mail.
        await page.locator("#ms-words").fill("question 12")
        await expect(rows).to_have_count(1)
        await open_and_back(rows.first)
        await expect(page.locator("#ms-words")).to_have_value("question 12")
        await expect(rows).to_have_count(1)
        await page.locator("#ms-words").fill("")
        await expect(rows).not_to_have_count(1)
        await page.locator("#front-messages .ch-chip", has_text="Private").click()
        await expect(rows).to_have_count(1)
        await open_and_back(rows.first)
        await expect(rows).to_have_count(1)
        await expect(rows).to_contain_text("Your appointment")
        # Another chip is not taken back to Messages, nor is a front page opened anew.
        if phone:
            await page.go_back()  # on the front page itself: only the chip goes (#6080)
            await expect(chip).to_have_attribute("aria-pressed", "false")
            await page.wait_for_function("() => history.state?.agentdeckFront === 'hold'")
        else:
            await page.locator('[data-ch-pick="all"]').click()
        await page.reload()
        await expect(chip).to_have_attribute("aria-pressed", "false")
        await expect(page.locator("#front-chats")).to_be_visible()
        await chip.click()
        await page.goto("about:blank")
        await page.goto(base + "/")
        await expect(chip).to_have_attribute("aria-pressed", "false")
        assert faults == []
        await browser.close()
