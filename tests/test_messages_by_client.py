"""See one client's messages at a time (#6622). The owner approved these scenarios before the
code: each test carries its own word for word, with made-up client names, and changes only on the
owner's word. Everyone and everything said here is made up."""

from __future__ import annotations

import re

import pytest
from test_messages_tab import _rows
from test_only_message_page import DENTIST, _find, private  # noqa: F401
from test_work_drafts import THREAD, _helper, _leave, deck, program  # noqa: F401
from test_work_threads import OWNER
from test_work_ui import _client

from agentdeck.services_link import MESSAGES
from agentdeck.work_threads import follow_once

LUNCH = "spaces/shop/threads/lunch"  # Example's, an hour old (the `private` fixture)
OTHERS = "spaces/van/threads/tyres"
BOTH = "spaces/fair/threads/stand"
NOBODY = "spaces/club/threads/walk"
EXAMPLE, OTHER, NONE = "client:example", "client:other", "none"


@pytest.fixture
def clients(private, program):  # noqa: F811
    """Given the Messages tab has conversations of Example, of Other, and of no known client."""
    projects = {"eerovil": ["example"], "example": ["other", "example"], "mine": ["*"]}
    private.state.config.messages.clients = projects
    program.place(OTHERS, "Van team", client="other")
    program.say(OTHERS, "Olli Sample", "The invoice for the tyres?", ago=50)
    program.place(BOTH, "Fair", client=None, clients=["example", "other"])
    program.say(BOTH, "Maija Example", "Who takes the stand?", ago=40)
    program.place(NOBODY, "Walking club", client=None)
    program.say(NOBODY, "Pekka Person", "An invoice for the hut", ago=30)
    return private


def _ids(html: str) -> list[str]:
    return [row.removeprefix("place:") for row in _rows(html)]


def _buttons(html: str) -> dict[str, tuple[str, bool, bool]]:
    """Each button over the list by its name: what it asks for, chosen, and with a dot."""
    found = re.findall(
        r'aria-pressed="(true|false)"[^>]*hx-vals="{&#34;box&#34;: &#34;([^&]*)&#34;[^>]*>'
        r"([^<]*)(<span class=\"ms-dot)?",
        html,
    )
    return {name.strip(): (box, on == "true", bool(dot)) for on, box, name, dot in found}


def _chosen(html: str) -> list[str]:
    return [name for name, (_box, on, _dot) in _buttons(html).items() if on]


def test_1_everything_at_first(clients):
    """When I open Messages
    Then All is chosen and I see every work conversation, as today"""
    html = _find(_client(clients))
    assert list(_buttons(html)) == ["All", "Example", "Other", "No client", "Private"]
    assert _chosen(html) == ["All"] and _ids(html) == [NOBODY, BOTH, OTHERS, LUNCH]


def test_2_one_client(clients):
    """When I tap Example
    Then I see only Example's conversations, newest first"""
    html = _find(_client(clients), box=EXAMPLE)
    assert _chosen(html) == ["Example"] and _ids(html) == [BOTH, LUNCH]


def test_3_a_conversation_of_two_clients(clients):
    """Given a conversation belongs to both Example and Other
    Then it is under Example and also under Other"""
    client = _client(clients)
    assert BOTH in _ids(_find(client, box=EXAMPLE)) and BOTH in _ids(_find(client, box=OTHER))
    assert BOTH not in _ids(_find(client, box=NONE))


def test_4_nobodys_conversation(clients):
    """Given a conversation has no known client
    Then it is under No client and under All, and under no client's name"""
    client = _client(clients)
    html = _find(client, box=NONE)
    assert _chosen(html) == ["No client"] and _ids(html) == [NOBODY]
    assert NOBODY in _ids(_find(client))
    assert NOBODY not in _ids(_find(client, box=EXAMPLE)) + _ids(_find(client, box=OTHER))


def test_5_older_ones_are_found(clients, program):  # noqa: F811
    """Given the 100 newest conversations are Other's
    When I tap Example
    Then I see Example's older conversations, not an empty list"""
    for n in range(100):
        program.place(f"t{n}", "Van team", client="other")
        program.say(f"t{n}", "Olli Sample", f"Tyre {n}", ago=n / 10)
    client = _client(clients)
    assert LUNCH not in _ids(_find(client))
    assert _ids(_find(client, box=EXAMPLE)) == [BOTH, LUNCH]


def test_6_search_inside_a_client(clients, program):  # noqa: F811
    """Given Example is chosen
    When I search for "invoice"
    Then I see only Example's matches
    And tapping All shows every work match, with my word still there"""
    mine = program.place("spaces/shop/threads/bill", "Shop team")
    program.say(mine, "Liisa Model", "Where is the invoice?", ago=20)
    program.place("gmail-own@home.example/2", "Your invoice", "Personal Gmail", "MAIL")
    program.say("gmail-own@home.example/2", "Dentist Example", "Attached", ago=1)
    client = _client(clients)
    html = _find(client, box=EXAMPLE, words="invoice")
    assert _chosen(html) == ["Example"] and _ids(html) == [mine]
    every = _find(client, words="invoice")
    assert _chosen(every) == ["All"] and _ids(every) == [mine, NOBODY, OTHERS]


@pytest.mark.parametrize("why", ["message", "approval"])
def test_7_another_client_needs_me(clients, program, why):  # noqa: F811
    """Given Example is chosen
    When a new message comes from Other, or an agent's message there waits for my approval
    Then the list stays on Example
    And Other's button gets a dot"""
    client = _client(clients)
    for one in [BOTH, OTHERS, LUNCH, NOBODY, THREAD]:
        program.seen[one] = program._in(one)[-1]["created"]
    before = _find(client, box=EXAMPLE)
    assert not any(dot for _box, _on, dot in _buttons(before).values() if _box != "private")
    if why == "message":
        program.say(OTHERS, "Olli Sample", "And the bill?")
    else:
        projects = dict(clients.state.config.messages.clients)
        _helper(clients, program)
        clients.state.config.messages.clients = projects
        assert _leave(client, "It is paid.", OTHERS, "claude_code:test:helper").status_code == 200
    html = _find(client, box=EXAMPLE)
    assert _chosen(html) == ["Example"] and _ids(html) == [BOTH, LUNCH]
    dots = {name: dot for name, (_box, _on, dot) in _buttons(html).items() if name != "Private"}
    assert dots == {"All": False, "Example": False, "Other": True, "No client": False}


def test_10_messages_cannot_be_read(clients, program):  # noqa: F811
    """Given Example is chosen
    When the message program does not answer
    Then the page says that messages are unavailable, not that there are none
    And when it answers again, Example is still chosen"""
    client = _client(clients)
    socket, clients.state.config.messages.socket = clients.state.config.messages.socket, "/nowhere"
    html = _find(client, box=EXAMPLE)
    assert "Messages unavailable right now." in html and "No messages" not in html
    kept = re.search(r'name="box" value="([^"]*)"', html)[1]  # what its next try sends
    clients.state.config.messages.socket = socket
    again = _find(client, box=kept)
    assert _chosen(again) == ["Example"] and _ids(again) == [BOTH, LUNCH]


def test_11_private_mail_stays_apart(clients):
    """When I tap Private
    Then I see only private mail
    And private mail is never under All, a client or No client"""
    client = _client(clients)
    html = _find(client, box="private")
    assert _chosen(html) == ["Private"] and _ids(html) == [DENTIST]
    for box in ("", EXAMPLE, OTHER, NONE):
        html = _find(client, box=box)
        assert len(_ids(html)) and DENTIST not in _ids(html)


def test_a_matter_is_whole_under_each_of_its_clients(clients, program):  # noqa: F811
    """Not a scenario of the owner's: conversations handled together show as one, and a choice
    that is gone shows everything. A client of no project gets no button (the real program knows
    the owner's own, which has only private mail): what is there is under No client."""
    db, client = clients.state.db, _client(clients)
    matter, _made = db.open_matter(program._about(LUNCH))
    db.join_matter(matter, program._about(BOTH), "owner")
    for box in (EXAMPLE, OTHER):
        html = _find(client, box=box)
        assert matter in _rows(html) and "2 conversations" in html
    gone = _find(client, box="client:gone")
    assert _chosen(gone) == ["All"] and matter in _rows(gone)
    program.place(NOBODY, "Walking club", client="personal")
    html = _find(client, box=NONE)
    assert "Personal" not in _buttons(html) and _ids(html) == [NOBODY]
    clients.state.config.messages.clients = {"mine": ["*"]}
    assert list(_buttons(_find(client, box=EXAMPLE))) == ["All", "Private"]


@pytest.mark.browser
@pytest.mark.parametrize("width", [390, 1500])
async def test_6_to_10_in_a_browser(clients, program, width):  # noqa: F811
    """8. Given Example is chosen
    When I open a conversation and go back
    Then Example is still chosen

    9. Given Example was chosen
    When I open the front page anew
    Then All is chosen

    Then 6, 7 and 10 on the page itself, also when a live update crosses the tap."""
    import asyncio
    import os

    from conftest import async_playwright
    from playwright.async_api import expect
    from test_web import _live_server

    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async def arrives(place: str, text: str) -> None:
        program.say(place, "Olli Sample", text)
        await follow_once(str(program.socket), clients.state.db, hold=0)
        clients.state.app_state.bus.publish(MESSAGES)

    async with _live_server(clients) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": width, "height": 844},
            service_workers="block",
            extra_http_headers=OWNER,
        )
        page.set_default_timeout(8000)
        faults: list[str] = []
        page.on("pageerror", lambda error: faults.append(str(error)))
        rows = page.locator('#front-messages .ch-row:not(:has(.ms-work))')

        def button(name: str):
            return page.locator("#front-messages .ch-chip", has_text=name)

        async def chosen(name: str, count: int) -> None:
            await expect(button(name)).to_have_attribute("aria-pressed", "true")
            await expect(rows).to_have_count(count)

        async def shot(name: str) -> None:
            if shots:
                await page.screenshot(path=f"{shots}/client-{name}-{width}.png")

        await page.goto(base + "/")
        await page.locator('[data-ch-pick="messages"]').click()
        await chosen("All", 4)
        await shot("all")
        await expect(button("Private")).to_be_in_viewport(ratio=1)
        await button("Example").click()
        await chosen("Example", 2)
        await shot("example")
        # 6
        words = page.locator("#ms-words")
        await words.fill("invoice")
        await expect(page.locator("#front-messages")).to_contain_text("Nothing found.")
        await expect(button("Example")).to_have_attribute("aria-pressed", "true")
        await button("All").click()
        await chosen("All", 2)
        await expect(words).to_have_value("invoice")
        await words.fill("")
        await chosen("All", 4)
        await button("Example").click()
        await chosen("Example", 2)
        # 8
        await rows.last.locator("a").click()
        await expect(page.locator("#work-people-list textarea")).to_be_visible()
        await page.go_back()
        await chosen("Example", 2)
        # 7: read here first, so that the dot is the new message's
        program.seen[OTHERS] = program._in(OTHERS)[-1]["created"]
        program.seen[BOTH] = program._in(BOTH)[-1]["created"]
        await arrives(OTHERS, "And the bill?")
        await expect(button("Other").locator(".ms-dot")).to_be_visible()
        await chosen("Example", 2)
        # A live update on its way when the button is tapped, and one that comes right after.
        held: list = []
        await page.route("**/partials/messages", lambda route: held.append(route))
        await arrives(OTHERS, "Hello?")
        while not held:
            await asyncio.sleep(0.05)
        await button("Other").click()
        while len(held) < 2:
            await asyncio.sleep(0.05)
        await arrives(OTHERS, "Anyone?")
        while len(held) < 3:
            await asyncio.sleep(0.05)
        for route in reversed(held):  # the oldest answer last
            try:
                await route.continue_()
            except Exception:  # one the page gave up
                pass
        await page.unroute("**/partials/messages")
        await chosen("Other", 2)
        await page.wait_for_timeout(500)
        await chosen("Other", 2)
        # 10
        socket = clients.state.config.messages.socket
        clients.state.config.messages.socket = "/nowhere"
        await arrives(OTHERS, "Still there?")
        await expect(page.locator("#front-messages")).to_contain_text("unavailable right now")
        await shot("away")
        clients.state.config.messages.socket = socket
        await arrives(OTHERS, "Good.")
        await chosen("Other", 2)
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        # 9
        await page.goto("about:blank")
        await page.goto(base + "/")
        await page.locator('[data-ch-pick="messages"]').click()
        await chosen("All", 4)
        assert faults == []
        await browser.close()
    await asyncio.sleep(0)
