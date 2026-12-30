"""A new message from the Messages tab or a Work's page (#6482). Everyone and everything
said here is made up. A1 to A9 are the acceptance cases on the issue."""

from __future__ import annotations

import os
import re
import uuid

import pytest
from message_program import made_up
from test_work_drafts import CHAT, _tend, _told, deck, program  # noqa: F401
from test_work_threads import ISSUE, OWNER, PRESS
from test_work_ui import WORK, _client

from agentdeck.web import new_work_start, routes_new_message
from agentdeck.work_overview import work_href
from agentdeck.work_threads import ADDRESS, HELPER, ThreadLink

SHOP = "spaces/shop"  # a space, where a message starts a new thread
AT = work_href(WORK.work_id) + "/threads"


@pytest.fixture
def client(deck, program):  # noqa: F811
    made_up(program, ISSUE)
    return _client(deck)


def _send(client, place: str, text: str = "In on Thursday", **fields):
    fields = {"id": str(uuid.uuid4()), "work": "", "place": place, "text": text, **fields}
    got = client.post("/new-message", data=fields, headers=PRESS)
    assert got.status_code in (200, 204), got.text
    return got


def _page(client, got) -> str:
    url = got.headers["hx-redirect"]
    seen = client.get(url, headers=OWNER, follow_redirects=False)
    url = seen.headers.get("location", url)  # once it has gone, to its conversation (#6543)
    return client.get(f"/partials{url}/threads", headers=OWNER).text


def test_a1_the_form_names_the_chats(client):
    people = client.post("/new-message/people", data={}, headers=PRESS)
    assert 'hx-post="/new-message/chats"' in people.text
    assert people.headers["cache-control"] == "no-store"

    def found(words: str) -> list[str]:
        got = client.post("/new-message/chats", data={"words": words}, headers=PRESS)
        return re.findall(r"<b>([^<]*)</b>", got.text)

    assert found("teppo") == ["Teppo Sample"] and found("lunch") == []
    assert set(found("")) >= {"Teppo Sample", "Shop team"}
    form = client.post("/new-message/write", data={"place": SHOP}, headers=PRESS).text
    assert "everyone there sees" in form and 'name="id"' in form


def test_a2_a3_an_own_message_goes_once_and_its_page_follows_it(client, deck, program):  # noqa: F811
    press = str(uuid.uuid4())
    first = _send(client, SHOP, id=press)
    assert _send(client, SHOP, id=press).headers["hx-redirect"] == first.headers["hx-redirect"]
    assert [one["seen"] for one in program.given] == ["new-topic"]
    program.arrive(press)
    _tend(deck)
    assert "In on Thursday" in _page(client, first) and "Nothing written yet" not in _page(
        client, first
    )
    again = _send(client, SHOP, id=press)
    assert again.headers["hx-redirect"] == work_href(f"place:{SHOP}/threads/{press}")
    assert len(program.given) == 1
    other = _send(client, SHOP, "And on Friday")  # the space is free for the next one
    assert other.headers["hx-redirect"] != first.headers["hx-redirect"] and len(program.given) == 2


@pytest.mark.parametrize("at_once", [True, False])
@pytest.mark.parametrize("to", ["space", "mail", "chat"])
def test_what_the_owner_begins_is_an_ordinary_conversation_once_sent(
    client,
    deck,  # noqa: F811
    program,  # noqa: F811
    monkeypatch,
    to,
    at_once,
):
    """#6543, S1 to S4: until it is known to have gone its page keeps it, and then a helper may
    connect it and leave an answer there."""
    db, press = deck.state.db, str(uuid.uuid4())
    chat = program.place("spaces/new-chat", "Niko Sample", kind="DIRECT_MESSAGE")
    program.say(chat, "Niko Sample", "Hi", ago=60)
    place = {"space": SHOP, "mail": MAIL, "chat": chat}[to]
    if at_once:
        send = program.send

        def sent(body):
            send(body)
            program.arrive(body["id"])
            return 200, {**program.replies[body["id"]], "id": body["id"]}

        monkeypatch.setattr(program, "send", sent)
    got = _send(client, place, id=press, subject="Tents")
    if not at_once:
        assert list(db.places_of_matters()) == [place]
        program.replies[press] |= {"state": "unsure", "reason": "No answer"}
        _tend(deck)
        assert list(db.places_of_matters()) == [place] and "not known" in _page(client, got)
        program.arrive(press)
        _tend(deck)
    landed = program.replies[press]["place"]
    assert db.places_of_matters() == {} and db.works_of_place(landed) == []
    assert "In on Thursday" in _page(client, got)
    assert db.draft(press).work_id == f"place:{landed}"
    assert db.suggest_thread(ThreadLink(WORK.work_id, landed, "Slack", None, HELPER, "why"))
    assert db.add_draft(landed, "Slack", None, f"place:{landed}", CHAT, "Yes", "1").text == "Yes"


@pytest.mark.parametrize("known_first", [True, False])
def test_an_issue_named_in_what_the_owner_begins_connects_it(client, deck, program, known_first):  # noqa: F811
    """S7: whichever is known first, the thread or that the message went. Each issue counts."""
    db, press = deck.state.db, str(uuid.uuid4())
    _send(client, SHOP, f"See {ISSUE}", id=press)
    program.arrive(press)
    thread = program.replies[press]["place"]
    works = [WORK.work_id, "github_issue:eerovil/agentdeck#999"]
    links = [ThreadLink(work, thread, "Google Chat", None, ADDRESS) for work in works]
    if known_first:
        db.follow_messages("file", 1, [], links)
        db.settle_draft(press, "sent", landed=thread)
    else:
        db.settle_draft(press, "sent", landed=thread)
        db.follow_messages("file", 1, [], links)
    assert sorted(db.works_of_place(thread)) == sorted(works) and db.places_of_matters() == {}


def test_a_refused_message_that_the_owner_closes_frees_its_chat(client, deck, program):  # noqa: F811
    """S4: nothing waits in the direct chat any more, so it is an ordinary one again."""
    db, press = deck.state.db, str(uuid.uuid4())
    chat = program.place("spaces/new-chat", "Niko Sample", kind="DIRECT_MESSAGE")
    program.say(chat, "Niko Sample", "Hi", ago=60)
    _send(client, chat, id=press)
    assert db.settle_draft(press, "refused", "No") and list(db.places_of_matters()) == [chat]
    assert db.dismiss_draft(press, db.draft(press).revision)
    assert db.places_of_matters() == {}


def test_a_matter_with_an_agent_or_two_conversations_is_kept(client, deck, program):  # noqa: F811
    """S5 and S6, and S8: opening the database again ends only what an old deck left."""
    from agentdeck.db_migrations import _let_go_of_sent_messages

    db, kept, thread = deck.state.db, [], f"{SHOP}/threads/"
    for asked, other in (("find out", ""), ("", "more")):
        press = str(uuid.uuid4())
        _send(client, SHOP, id=press)
        [matter] = set(db.places_of_matters().values()) - set(kept)
        if asked:
            assert db.ask_matter(matter, "press", "example/shop", asked)
        else:
            place = {"id": thread + other, "service": "Google Chat", "link": None}
            db.join_matter(matter, {**place, "clients": ["example"]}, "owner")
        program.arrive(press)
        _tend(deck)
        kept.append(matter)
    assert set(db.places_of_matters().values()) == set(kept)

    old = {"id": thread + "old", "service": "Google Chat", "link": None, "clients": ["example"]}
    left = db.open_matter(old)[0]
    waiting = db.open_matter({**old, "id": thread + "waits"})[0]
    db.own_reply(str(uuid.uuid4()), thread + "waits", waiting, "Hello", "1")
    for _ in range(2):
        with db._lock, db._conn:
            _let_go_of_sent_messages(db._conn)
        assert set(db.places_of_matters().values()) == {*kept, waiting}
    assert db.matter(left).became == f"place:{thread}old"


def test_a4_words_are_kept_when_nothing_was_saved(client, program, monkeypatch):  # noqa: F811
    monkeypatch.setattr(program, "send", lambda body: (409, {"error": "The chat changed"}))
    page = _page(client, _send(client, SHOP))
    assert "Not sent. The chat changed" in page and "In on Thursday</textarea>" in page
    assert "another message waits" in _send(client, SHOP, "Second").text  # A8
    program.__exit__()
    away = _send(client, SHOP)
    assert "Nothing was sent" in away.text and "hx-redirect" not in away.headers


@pytest.fixture
def agents(monkeypatch):
    """The first messages of the agents started."""
    started = []

    async def start_agent(*args, brief="", **more):
        started.append(brief)
        return {"early": "started"}

    monkeypatch.setattr(new_work_start, "start_agent", start_agent)
    monkeypatch.setattr("agentdeck.web.routes_messages._projects", lambda *_: ["example/shop"])
    monkeypatch.setattr(new_work_start, "controller_repo", lambda *_: (object(), object()))
    return started


def test_a5_an_agent_without_a_work_starts_once(client, monkeypatch, agents):
    with monkeypatch.context() as none:
        none.setattr("agentdeck.web.routes_messages._projects", lambda *_: [])
        assert "Pick a project" in _send(client, SHOP, who="agent").text
    assert "hx-redirect" in _send(client, SHOP, "tell them I am in", who="agent").headers
    assert "asked about that chat already" in _send(client, SHOP, who="agent").text
    assert len(agents) == 1 and "tell them I am in" in agents[0] and SHOP in agents[0]


def test_a6_an_own_message_from_a_work_is_linked_to_it(client, deck, program):  # noqa: F811
    press = str(uuid.uuid4())
    got = _send(client, SHOP, id=press, work=WORK.work_id)
    assert got.status_code == 204 and got.headers["hx-trigger"] == "new-message-sent"
    assert _send(client, SHOP, id=press, work=WORK.work_id).status_code == 204
    assert len(program.given) == 1
    program.arrive(press)
    _tend(deck)
    places = [link.place for link in deck.state.db.work_threads(WORK.work_id)]
    assert f"{SHOP}/threads/{press}" in places and SHOP not in places
    assert "In on Thursday" in client.get("/partials" + AT, headers=OWNER).text


def test_a7_a_works_own_agent_is_asked_once_for_a_press(client, deck, monkeypatch):  # noqa: F811
    press, before = str(uuid.uuid4()), len(_told(deck))
    for _ in range(2):
        got = _send(client, SHOP, "tell them it is fixed", id=press, work=WORK.work_id, who="agent")
        assert "Asked" in got.text and got.headers["hx-retarget"] == "#new-message-body"
    told = _told(deck)[before:]
    assert len(told) == 1 and "tell them it is fixed" in str(told) and SHOP in str(told)
    monkeypatch.setattr(routes_new_message, "may_read", lambda *_: False)
    form = client.post(
        "/new-message/write", data={"place": SHOP, "work": WORK.work_id}, headers=PRESS
    ).text
    assert 'name="who"' not in form and "Send</button>" in form
    refused = _send(client, SHOP, work=WORK.work_id, who="agent").text
    assert "cannot write there" in refused and len(_told(deck)) == before + 1


def test_a8_a_chat_in_use_refuses_in_words(client, deck, program):  # noqa: F811
    _send(client, SHOP)
    before = len(_told(deck))
    assert "waits in that chat" in _send(client, SHOP, work=WORK.work_id).text
    assert SHOP not in [link.place for link in deck.state.db.work_threads(WORK.work_id)]
    assert "waits in that chat" in _send(client, SHOP, work=WORK.work_id, who="agent").text
    assert "waits in that chat" in _send(client, SHOP, who="agent").text
    assert len(program.given) == 1 and len(_told(deck)) == before


def test_a8_done_frees_a_chat_that_an_agent_left_without_a_draft(client, deck, agents, program):  # noqa: F811
    first = _send(client, SHOP, who="agent").headers["hx-redirect"]
    before = len(_told(deck))
    for more in (
        {},
        {"who": "agent"},
        {"work": WORK.work_id},
        {"work": WORK.work_id, "who": "agent"},
    ):
        assert f'<a href="{first}">Open it</a>' in _send(client, SHOP, **more).text
    assert program.given == [] and len(_told(deck)) == before and len(agents) == 1
    done = {"place": SHOP, "up_to": "2026-01-01T00:00:00+00:00"}
    client.post(first + "/threads/handled", data=done, headers=PRESS)
    assert first not in client.get("/partials/messages", headers=OWNER).text
    second = _send(client, SHOP, who="agent").headers["hx-redirect"]
    assert second != first and len(agents) == 2


@pytest.mark.parametrize("path", ["", "/people", "/chats", "/write"])
def test_a9_only_for_the_owner(client, program, path):  # noqa: F811
    data = {"id": str(uuid.uuid4()), "place": SHOP, "text": "Hello"}
    other = {**PRESS, "tailscale-user-login": "someone@example.com"}
    assert client.post("/new-message" + path, data=data, headers=OWNER).status_code == 403
    got = client.post("/new-message" + path, data=data, headers=other)
    assert got.status_code == 403 or path == "/people" and "Shop team" not in got.text
    assert program.given == []


def test_the_openers_are_where_messages_are(client, deck):  # noqa: F811
    front = client.get("/", headers=OWNER).text
    assert re.search(
        r'data-new-message-open>[^<]*</button>\s*<input type="search"[^>]*>'
        r'\s*<div class="front-rows" id="front-messages"',
        front,
    )
    deck.state.config.messages.socket = ""
    assert "data-new-message-open" not in client.get("/", headers=OWNER).text


@pytest.mark.browser
@pytest.mark.parametrize("width", [390, 1500])
async def test_a10_the_form_in_a_browser(deck, program, width):  # noqa: F811
    """Typed words stay through a live update and through closing the form, then go once."""
    from conftest import async_playwright
    from playwright.async_api import expect
    from test_web import _live_server

    from agentdeck.services_link import MESSAGES

    made_up(program, ISSUE)
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(deck) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 844},
            service_workers="block",
            extra_http_headers=OWNER,
        )
        page.set_default_timeout(4000)
        faults: list[str] = []
        page.on("pageerror", lambda error: faults.append(str(error)))
        await page.goto(base + "/#messages")
        opener = page.locator("[data-new-message-open]")
        await opener.click()
        await page.locator("#nm-words").fill("teppo")
        await expect(page.locator(".nm-chat")).to_have_count(1)
        await page.locator(".nm-chat").click()
        box = page.locator(".nm-write textarea")
        await box.fill("In on Thursday")
        deck.state.app_state.bus.publish(MESSAGES)
        await page.wait_for_timeout(500)
        await expect(box).to_have_value("In on Thursday")
        await expect(box).to_be_focused()
        await page.locator("[data-new-message-close]").click()
        await expect(box).to_be_hidden()
        await opener.click()
        await expect(box).to_have_value("In on Thursday")
        await page.get_by_role("button", name="Change").click()
        await page.locator(".nm-chat", has_text="Teppo").click()
        await expect(box).to_have_value("In on Thursday")
        if shots:
            await page.screenshot(path=f"{shots}/new-message-{width}.png")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await page.get_by_role("button", name="Send", exact=True).click()
        await expect(page.locator("#work-people-list")).to_contain_text("In on Thursday")
        assert len(program.given) == 1
        await page.goto(base + "/#messages")  # and a brand new email (#6525)
        await opener.click()
        await page.locator("#nm-words").fill("sari")
        await page.locator(".nm-chat", has_text="new email").click()
        await expect(box).to_be_focused()  # the form puts the cursor there a moment after it shows
        await page.locator("[name=subject]").fill("Tents")
        await box.fill("When?")
        if shots:
            await page.screenshot(path=f"{shots}/new-email-{width}.png")
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        await page.get_by_role("button", name="Send", exact=True).click()
        await expect(page.locator("#work-people-list")).to_contain_text("sari@tents.example")
        assert program.given[-1]["text"] == "Subject: Tents\n\nWhen?" and len(program.given) == 2
        assert faults == []
        await browser.close()


MAIL = "gmail-me/to:sari@tents.example"


def test_n1_n2_n11_the_form_offers_people_and_a_whole_address(client, program, monkeypatch):  # noqa: F811
    def found(words: str) -> str:
        return client.post("/new-message/chats", data={"words": words}, headers=PRESS).text

    assert MAIL in found("sari") and "Sari Supplier" in found("sari")
    assert "gmail-me/to:new.person@example.org" in found("new.person@example.org")
    assert "type the whole address" in found("new.person@")
    form = client.post("/new-message/write", data={"place": MAIL}, headers=PRESS).text
    assert "sari@tents.example" in form and 'name="subject"' in form and "work account" in form
    assert (
        'name="subject"'
        not in client.post("/new-message/write", data={"place": SHOP}, headers=PRESS).text
    )
    answer = program.answer

    def older(target: str):
        return {k: v for k, v in answer(target).items() if k != "people"}

    monkeypatch.setattr(program, "answer", older)
    assert "Teppo Sample" in found("teppo") and MAIL not in found("sari")


@pytest.mark.parametrize("work", ["", WORK.work_id])
def test_n3_n4_n7_n8_a_new_email_goes_once_and_its_page_follows_it(client, deck, program, work):  # noqa: F811
    press = str(uuid.uuid4())
    assert "Write a subject first" in _send(client, MAIL, work=work, subject=" ").text
    assert program.given == []
    got = _send(client, MAIL, "When?", id=press, work=work, subject="Tents\r\nBcc: x")
    _send(client, MAIL, "When?", id=press, work=work, subject="Tents")
    assert "waits in that chat" in _send(client, MAIL, "Again", work=work, subject="Two").text
    assert [(one["place"], one["text"]) for one in program.given] == [
        (MAIL, "Subject: Tents Bcc: x\n\nWhen?")
    ]
    program.arrive(press)
    _tend(deck)
    page = client.get("/partials" + AT, headers=OWNER).text if work else _page(client, got)
    assert "When?" in page and "Tents Bcc: x" in page and "new email" not in page
    assert "Subject:" not in page
    _send(client, MAIL, "More", work=work, subject="Next")  # the address is free again
    assert len(program.given) == 2


def test_n5_n6_n7_an_agent_only_drafts_a_new_email(client, deck, program, agents):  # noqa: F811
    assert "hx-redirect" in _send(client, MAIL, "ask when", who="agent").headers
    assert "brand new email to sari@tents.example" in agents[0] and "`Subject: `" in agents[0]
    other = "gmail-me/to:new.person@example.org"
    before = len(_told(deck))
    assert "Asked" in _send(client, other, "ask when", work=WORK.work_id, who="agent").text
    assert "brand new email to new.person@example.org" in str(_told(deck)[before:])

    def leave(text: str):
        body = {"place": other, "text": text, "topic": True}
        return client.post(f"/api/sessions/{CHAT}/drafts", json=body)

    for unfit in ("When?", "Subject: \n\nWhen?", "Subject: Tents"):
        assert leave(unfit).status_code == 422, unfit
    deck.state.config.messages.clients = {"eerovil": ["another"]}
    assert leave("Subject: Tents\n\nWhen?").status_code == 403
    deck.state.config.messages.clients = {"eerovil": ["example"]}
    assert leave("Subject: Tents\n\nWhen?").status_code == 200
    page = client.get("/partials" + AT, headers=OWNER).text
    assert "To: new.person@example.org" in page and "Subject: Tents" in page
    assert "Open in the inbox" not in page.split("wt-draft")[1].split("</form>")[0]
    assert program.given == []


def test_n9_an_uncertain_new_email_is_looked_for_in_sent_mail(client, deck, program):  # noqa: F811
    press = str(uuid.uuid4())
    got = _send(client, MAIL, id=press, subject="Tents")
    program.replies[press] |= {"state": "unsure", "reason": "No answer"}
    _tend(deck)
    page = _page(client, got)
    assert "not known whether it was sent" in page and "Look in Gmail" in page
    assert "Try again" not in page and len(program.given) == 1
