"""Later (#5341) and what is left of Hide (#2238, removed by #5766).

Hide, Archive and Bring back are gone. A plain hide taken before that stays in the
``work_hidden`` table, and nothing reads it.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from agentdeck import gh_cli
from agentdeck.work_hidden import asked_now
from agentdeck.work_overview import work_href

# --- the rule ------------------------------------------------------------------------------------


def test_the_questions_a_work_asks_are_named_one_by_one():
    """Each open question of the Work's chats on its own."""
    from types import SimpleNamespace

    from agentdeck.work_overview import WorkAttention

    asking = WorkAttention(
        "chat-a",
        "A",
        "waiting",
        "/a",
        asks=True,
        question_key="questions-1",
        question_ids=("chat-a:q1", "chat-a:q2"),
    )
    done = WorkAttention("chat-b", "B", "stalled", "/b", question_ids=("chat-b:old",))
    card = SimpleNamespace(attention=(asking, done), chat_key="chat-a")
    assert asked_now(card) == {"chat-a:q1", "chat-a:q2"}
    assert asked_now(SimpleNamespace()) == frozenset()

    # A question known only from the chat's text is named by it, so a different one is new.
    from agentdeck.web.work_view import _open_question

    insight = SimpleNamespace(session_key="chat-c")
    state = SimpleNamespace(open_question_for=lambda key: None)
    ids = _open_question(state, None, insight, SimpleNamespace(question="Which one?"))[-1]
    assert ids == ("text:chat-c:Which one?",)
    assert _open_question(state, None, insight, SimpleNamespace(question=""))[-1] == ()


# --- the store -----------------------------------------------------------------------------------


def _plain_hide(db, work_id):
    """A hide as the deck wrote it before #5766: a row with no ``until``."""
    with db._conn:
        db._conn.execute(
            "INSERT INTO work_hidden (work_id, hidden_at, comments) VALUES (?, ?, ?)",
            (work_id, "2026-09-26T10:00:00+00:00", 1),
        )


def _hide_rows(db):
    return [tuple(row) for row in db._conn.execute("SELECT work_id, until FROM work_hidden")]


def test_a_put_off_writes_only_over_the_date_its_press_saw(tmp_path):
    """Later (#5341): a press from an older view never overwrites a newer choice, and a plain
    hide from before #5766 is no date to have seen."""
    from agentdeck.db import Db

    db = Db(tmp_path / "control.sqlite3")
    work_id = "github_issue:eerovil/agentdeck#2147"
    until = "2026-12-13T06:00:00+00:00"
    later = "2026-12-14T06:00:00+00:00"

    _plain_hide(db, work_id)
    assert db.work_dates() == {}
    # Nor can a press name the old hide as the date it saw.
    assert db.put_off_work(work_id, until, [], "2026-09-26T10:00:00+00:00") is False
    assert db.put_off_work(work_id, until, ["b", "a", "a"], "") is True
    first = db.work_dates()[work_id]
    assert (first.until.isoformat(), first.questions, first.set_by) == (until, ("a", "b"), "")
    # A second press that saw no date, or an older one, changes nothing.
    assert db.put_off_work(work_id, later, [], "") is False
    assert db.put_off_work(work_id, later, [], "old") is False
    assert db.work_dates()[work_id] == first
    # A press over the date it saw replaces it, the chat that set it included.
    db.set_work_date(work_id, first.until.replace(day=20), [], "claude_code:main:a")
    agents = db.work_dates()[work_id]
    assert agents.set_by == "claude_code:main:a"
    assert db.put_off_work(work_id, later, [], agents.written_at)
    assert (db.work_dates()[work_id].questions, db.work_dates()[work_id].set_by) == ((), "")


# --- through the deck ----------------------------------------------------------------------------


class _NoGh:
    """A visibility press never calls GitHub."""

    calls = 0

    async def __call__(self, *args, **kwargs):
        type(self).calls += 1
        raise AssertionError("a visibility change must not call gh")


def _deck(tmp_path, monkeypatch):
    """A real Release blocked Work — held for the owner — read through the deck's issue record."""
    from test_work_ui import WORK, _add, _app, _board, _hold

    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:worker", WORK)
    _hold(app, WORK)
    record = {}
    app.state.issues.cached_issues = lambda refs: {
        (WORK.repository, WORK.number): {
            "title": "Put me off",
            "state": "open",
            "is_pr": False,
            **record,
        }
    }
    monkeypatch.setattr(gh_cli, "run_once", _NoGh())
    return app, record


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


def _visibility(client, action, **headers):
    from test_work_ui import WORK

    return client.post(
        work_href(WORK.work_id) + "/visibility", data={"action": action}, headers=headers
    )


def _ids(rows):
    return [row.card.work_id for row in rows]


@pytest.mark.asyncio
async def test_an_old_plain_hide_keeps_a_work_out_of_nothing(tmp_path, monkeypatch):
    """#5766: a Work hidden before Hide was removed is listed as if it never was, on the front
    page, the Inbox (#5349) and its own page, with no Hide, Bring back or Hidden list; its row
    stays in the table, and Later still works over it."""
    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    db = app.state.control_db
    _plain_hide(db, WORK.work_id)
    client = _client(app)
    before = await app.state.work_overview.current()
    assert _ids(before.front.needs_you) == [WORK.work_id]
    # The Inbox page lists it as a card under its kind, counted in its heading and in the top
    # bar's link; the rest of the deck is a row of count chips.
    inbox = client.get("/inbox").text
    assert 'article class="fr ib-card' in inbox and f'data-work-id="{WORK.work_id}"' in inbox
    assert 'data-inbox-count sse-swap="works-inbox-count" hx-swap="innerHTML">1<' in inbox
    assert 'sse-connect="/events?view=works-inbox"' in inbox
    assert 'class="ib-group" data-key="group:' in inbox and "Nothing needs you" not in inbox
    assert 'class="inbox-nav-link" href="/inbox" data-needs="1"' in inbox
    assert 'class="ib-rest"' in inbox and 'href="/"' in inbox
    front = client.get("/", params={"chats": "0"}).text
    chats = _client(app).get("/", params={"front": "chats"}).text  # the list of chats (#5763)
    page = client.get(work_href(WORK.work_id)).text
    assert f'data-work-id="{WORK.work_id}"' in front and "Needs you" in page
    assert "ch-row" in chats and f'data-work-id="{WORK.work_id}"' in chats
    panel = client.get(work_href(WORK.work_id) + "/inbox").text
    # The Work in view, not its chat over it (#6337).
    assert f'href="{work_href(WORK.work_id)}#work">Work page</a>' in panel
    assert 'value="later"' in panel
    for text in (inbox, front, chats, page, panel):
        assert 'value="hide"' not in text and 'value="unhide"' not in text
        assert "view=hidden" not in text and "Bring back" not in text
    # A bookmark of the old list lands on the front page.
    old = client.get("/works", params={"view": "hidden"}, follow_redirects=False)
    assert (old.status_code, old.headers["location"]) == (302, "/")
    assert _hide_rows(db) == [(WORK.work_id, None)]

    assert _later(client).status_code == 200
    front = app.state.work_overview.overview.front
    assert _ids(front.needs_you) == [] and _ids(front.parked) == [WORK.work_id]
    inbox = client.get("/inbox").text
    assert "Nothing needs you." in inbox and f'data-work-id="{WORK.work_id}"' not in inbox
    assert 'hx-swap="innerHTML">0<' in inbox and 'data-needs="0"' in inbox
    assert _NoGh.calls == 0


@pytest.mark.asyncio
async def test_the_inbox_page_streams_its_cards_count_and_chips(tmp_path, monkeypatch):
    """#5349: ``/inbox`` follows the overview: its cards, its heading's count, its chips."""
    from test_change_budget import _EventsRequest, _until
    from test_work_ui import WORK

    import agentdeck.web.routes_sse as sse

    app, _record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    await app.state.work_overview.current()
    stream = sse._stream(_EventsRequest(app, view="works-inbox"))
    primed = await _until(stream, "event: works-inbox\n")
    assert "event: works-inbox\n" in primed and f'data-work-id="{WORK.work_id}"' in primed
    assert "event: works-inbox-count\ndata: 1\n" in primed
    assert "Also on the deck" in primed

    assert _later(client).status_code == 200
    pushed = await _until(stream, "event: works-inbox\n")
    assert "event: works-inbox-count\ndata: 0\n" in pushed
    assert 'data-key="empty"' in pushed
    await stream.aclose()


@pytest.mark.parametrize(
    "data", [{"action": "hide"}, {"action": "unhide"}, {}], ids=["hide", "unhide", "none"]
)
def test_an_unknown_visibility_action_is_refused(tmp_path, monkeypatch, data):
    """Hide and Bring back among them (#5766), as a page from before the removal sends them."""
    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    db = app.state.control_db
    _plain_hide(db, WORK.work_id)
    response = _client(app).post(work_href(WORK.work_id) + "/visibility", data=data)

    assert response.status_code == 422 and "not a visibility action" in response.text
    assert _hide_rows(db) == [(WORK.work_id, None)]


@pytest.mark.parametrize(
    "headers",
    [{"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}],
    ids=["origin", "fetch-site"],
)
def test_a_cross_site_visibility_change_is_refused(tmp_path, monkeypatch, headers):
    app, _record = _deck(tmp_path, monkeypatch)

    response = _visibility(_client(app), "finish", **headers)

    assert response.status_code == 403 and app.state.control_db.work_signoffs() == {}


# --- in the browser ------------------------------------------------------------------------------


@pytest.mark.browser
@pytest.mark.asyncio
async def test_later_on_a_phone(tmp_path, monkeypatch):
    from conftest import async_playwright
    from test_web import _live_server
    from test_work_actions import _no_overflow
    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 320, "height": 640}, service_workers="block"
        )
        # Later (#5341): the open Inbox card (#5349) offers three times on the phone's own
        # clock; a pick puts it off and its Parked row says until when. The Work has
        # waited long enough to be drawn as one line on the front page: its card still opens.
        from agentdeck import work_story

        monkeypatch.setattr(work_story, "idle_days", lambda row, now: 3)
        await app.state.work_overview.refresh()
        await page.goto(base + "/inbox")
        shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
        await page.wait_for_function("window.htmx")
        row = page.locator(f'#works-inbox article[data-inbox][data-work-id="{WORK.work_id}"]')
        body = row.locator("a.fr-body")
        await body.click()
        opener = page.locator("[data-fr-panel] [data-fr-later-open]")
        await opener.wait_for()
        await opener.click()
        picks = page.locator("[data-fr-panel] .fr-later-pick")
        assert await picks.count() == 3
        times = await page.locator("[data-fr-panel] [data-fr-later-at]").all_text_contents()
        assert all(len(text) == 5 and text[2] == ":" for text in times), times
        assert times[1:] == ["08:00", "08:00"]
        await _no_overflow(page, 320)
        if shots:
            await page.screenshot(path=str(Path(shots) / "issue-5341-later.png"))
        # The deck takes seconds to answer (#5592): the pressed time says so at once, and a tap
        # on another meanwhile sends nothing, so no refusal lands over the receipt.
        presses = []
        answer = asyncio.Event()

        async def slow(route):
            presses.append(route.request.post_data)
            await answer.wait()
            if len(presses) == 1:
                await route.abort()
            elif len(presses) == 2:
                await route.fulfill(
                    status=409, content_type="text/html", body="<p data-wd-receipt>Refused.</p>"
                )
            elif len(presses) == 3:
                await route.fulfill(status=404, json={"detail": "not a Work id"})
            else:
                await route.continue_()

        await page.route("**/visibility", slow)
        for tries, pick in (
            (1, picks.nth(1)),
            (2, picks.nth(1)),
            (3, picks.nth(1)),
            (4, picks.first),
        ):
            answer.clear()
            await pick.click()
            await page.wait_for_function(
                "document.querySelector('.fr-later-pick[data-fr-going]')?.textContent"
                ".includes('Putting off')"
            )
            assert await page.locator("[data-fr-panel] .fr-later-result").text_content() == ""
            assert [await each.is_disabled() for each in await picks.all()] == [True] * 3
            if shots and tries == 4:
                await page.screenshot(path=str(Path(shots) / "issue-5592-going.png"))
            await picks.nth(2).click(force=True)
            await opener.click()  # nor does Later shut the times the answer is drawn among
            assert await picks.first.is_visible()
            assert "Putting off" in await page.locator("[data-fr-going]").text_content()
            answer.set()
            if tries < 4:  # no answer, then refusals: it says so, and the times come back
                said = ("May have been put off", "Refused.", "Not put off: not a Work id.")[
                    tries - 1
                ]
                await page.locator(".fr-later-result", has_text=said).wait_for()
                again = page.locator("[data-fr-panel] [data-fr-later-at]")
                assert await again.all_text_contents() == times
                assert [await each.is_disabled() for each in await picks.all()] == [False] * 3
        await page.locator("[data-fr-panel] .fr-later-result [data-wd-receipt]").wait_for()
        # Taken, the times and their opener are gone and the receipt is what is left.
        assert await picks.count() == 0 and await opener.count() == 0
        await page.wait_for_function(
            "getComputedStyle(document.querySelector('.ib-card.fr-open .ib-line'), '::after')"
            ".content.includes('Put off')"
        )
        if shots:
            await page.screenshot(path=str(Path(shots) / "issue-5592-done.png"))
        assert len(presses) == 4, presses
        assert (
            "Put off until" in await page.locator("[data-fr-panel] .fr-later-result").text_content()
        )
        assert app.state.control_db.work_dates()[WORK.work_id].questions == ()

        await page.goto(base + "/#front-group-parked")
        waits = page.locator(f'[data-work-id="{WORK.work_id}"] .ch-label', has_text="Waiting until")
        await waits.first.wait_for()
        await _no_overflow(page, 320)
        if shots:
            await page.screenshot(path=str(Path(shots) / "issue-5766-parked.png"))
        assert _NoGh.calls == 0
        await browser.close()


def _later(client, *, asked="[]", seen="", until=None, action_id="later-1"):
    from datetime import UTC, datetime, timedelta

    from test_work_ui import WORK

    moment = until or (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    return client.post(
        work_href(WORK.work_id) + "/visibility",
        data={
            "action": "later",
            "until": moment,
            "asked": asked,
            "seen": seen,
            "client_action_id": action_id,
        },
    )


@pytest.mark.asyncio
async def test_later_puts_a_work_off_until_its_time_and_it_comes_back_by_itself(
    tmp_path, monkeypatch
):
    """Later (#5341) through the deck: the panel binds the press to what it showed, the
    Work waits under Parked and says until when (#5766), a replay writes nothing, the refresher
    wakes at the time, and a passed time brings it back."""
    from datetime import UTC, datetime, timedelta

    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    await app.state.work_overview.current()
    panel = client.get(work_href(WORK.work_id) + "/inbox").text
    assert 'name="action" value="later"' in panel and 'name="asked" value="[]"' in panel
    assert 'name="seen" value=""' in panel and "data-fr-later-open" in panel

    # Refused before anything is written: a time Later does not offer. A question the row
    # never showed: the epic's test below, whose press goes through the same check.
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    far = (datetime.now(UTC) + timedelta(days=9)).isoformat()
    assert _later(client, until=past, action_id="p").status_code == 422
    assert _later(client, until=far, action_id="f").status_code == 422
    assert _later(client, until="2026-12-13T08:00:00", action_id="n").status_code == 422
    assert app.state.control_db.work_dates() == {}

    # One the row showed was answered meanwhile: nothing new, so it is put off for what the
    # row showed.
    until = datetime.now(UTC) + timedelta(hours=3)
    response = _later(client, until=until.isoformat(), asked='["chat:x:text:4"]')
    assert response.status_code == 200 and "Put off until" in response.text
    overview = app.state.work_overview.overview
    assert _ids(overview.front.parked) == [WORK.work_id] and _ids(overview.front.needs_you) == []
    assert overview.next_date == until
    assert app.state.work_overview._work_deadline <= until
    date = app.state.control_db.work_dates()[WORK.work_id]
    assert date.questions == ("chat:x:text:4",)
    assert "Waiting until" in client.get("/", params={"chats": "0"}).text

    # The same press again gets its first answer and writes nothing; a new press on a Work
    # that no longer needs you is refused (a press racing another write: the store test).
    again = _later(client, until=(until + timedelta(hours=1)).isoformat())
    assert again.status_code == 200 and again.text == response.text
    assert app.state.control_db.work_dates()[WORK.work_id] == date
    assert f'name="seen" value="{date.written_at}"' in client.get(
        work_href(WORK.work_id) + "/inbox"
    ).text
    stale = _later(client, seen=date.written_at, action_id="later-2")
    assert stale.status_code == 409 and "needs you" in stale.text
    assert app.state.control_db.work_dates()[WORK.work_id] == date

    # Its time passes: the next pass brings it back. The passed date stays until a chat of the
    # Work moves, and Later can be pressed over it.
    db = app.state.control_db
    with db._conn:
        db._conn.execute(
            "UPDATE work_hidden SET until = ?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
        )
    await app.state.work_overview.refresh()
    assert _ids(app.state.work_overview.overview.front.needs_you) == [WORK.work_id]
    assert app.state.work_overview.overview.next_date is None
    again = _later(client, seen=date.written_at, action_id="later-3")
    assert again.status_code == 200, again.text
    assert app.state.control_db.work_dates()[WORK.work_id].until > datetime.now(UTC)
    assert _NoGh.calls == 0


# --- an epic's or a map's card (#6113) -----------------------------------------------------------


def _epic_deck(tmp_path, monkeypatch, labels=()):
    """A parent issue whose two sub-issues' chats stopped: one Inbox card for both."""
    from test_work_ui import OTHER, WORK, _add, _app, _board, _hold

    from agentdeck.work import WorkRef

    epic = WorkRef("eerovil/agentdeck", 40)
    app = _app(tmp_path, board=_board())
    _add(app, "claude_code:test:one", WORK)
    _add(app, "claude_code:test:two", OTHER)
    _hold(app, WORK, OTHER)
    parent = {"parent": "https://api.github.com/repos/eerovil/agentdeck/issues/40"}
    records = {
        40: {
            "title": "The epic",
            "labels": [{"name": name} for name in labels],
            "subIssues": {"total": 3, "completed": 1},
        },
        WORK.number: {"title": "Part one", **parent},
        OTHER.number: {"title": "Part two", **parent},
    }
    app.state.issues.cached_issues = lambda refs: {
        (repository, number): {"state": "open", "is_pr": False, **records[number]}
        for repository, number in refs
        if number in records
    }
    monkeypatch.setattr(gh_cli, "run_once", _NoGh())
    return app, epic, {WORK.work_id, OTHER.work_id}


def _press(client, epic, panel, action_id, **changes):
    """The press the panel's own form sends, its hidden fields read from the page."""
    import html
    import re
    from datetime import UTC, datetime, timedelta

    data = {"client_action_id": action_id}
    data["until"] = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    for name, value in re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', panel):
        data.setdefault(name, []).append(html.unescape(value))
    return client.post(work_href(epic.work_id) + "/visibility", data={**data, **changes})


@pytest.mark.parametrize("labels", [(), ("wayfinder:map",)], ids=["epic", "map"])
@pytest.mark.asyncio
async def test_later_on_an_epics_card_puts_off_every_part_that_waits(
    tmp_path, monkeypatch, labels
):
    from test_work_ui import OTHER, WORK

    app, epic, parts = _epic_deck(tmp_path, monkeypatch, labels)
    client = _client(app)
    overview = await app.state.work_overview.current()
    assert _ids(overview.front.needs_you) == [epic.work_id]
    inbox = client.get("/inbox").text
    assert inbox.count("data-fr-later-card") == 1 and "data-inbox>" not in inbox
    url = work_href(epic.work_id) + "/later"
    panel = client.get(url).text
    assert "Puts off all 2" in panel
    assert all(f'name="work" value="{part}"' in panel for part in parts)

    # A press that did not show every part that waits, or a malformed one, writes nothing.
    db = app.state.control_db
    one = _press(client, epic, panel, "a", work=[WORK.work_id], asked=["[]"], seen=[""])
    assert one.status_code == 409 and "Another part needs you" in one.text
    assert _press(client, epic, panel, "b", seen=[""]).status_code == 422
    # Nor does one where a part got a date meanwhile: all of them, or none.
    until = "2099-01-04T07:00:00+00:00"
    works = [(WORK.work_id, [], ""), (OTHER.work_id, [], "an older date")]
    assert db.put_off_works(until, works) is False
    # Nor does one where a part the panel showed asks something new.
    with monkeypatch.context() as patch:
        patch.setattr(
            "agentdeck.web.routes_works.asked_now",
            lambda card: frozenset({"new"} if card.work_id == OTHER.work_id else ()),
        )
        new = _press(client, epic, panel, "c")
    assert new.status_code == 409 and "something new" in new.text
    assert db.work_dates() == {}

    done = _press(client, epic, panel, "d")
    assert done.status_code == 200 and "2 Works put off until" in done.text
    assert set(db.work_dates()) == parts
    front = app.state.work_overview.overview.front
    assert _ids(front.needs_you) == [] and _ids(front.parked) == [epic.work_id]
    assert "Nothing here waits for you" in client.get(url).text
    assert _NoGh.calls == 0


@pytest.mark.asyncio
async def test_later_on_an_epic_that_asks_itself_covers_its_parts(tmp_path, monkeypatch):
    from test_work_ui import OTHER, WORK, _add, _hold

    app, epic, parts = _epic_deck(tmp_path, monkeypatch)
    _add(app, "claude_code:test:own", epic)
    _hold(app, epic, WORK, OTHER)
    client = _client(app)
    front = (await app.state.work_overview.current()).front
    assert _ids(front.needs_you) == [epic.work_id] and front.needs_you[0].lead is None
    # Its card opens in place too, and the Later inside says how many it covers.
    panel = client.get(work_href(epic.work_id) + "/inbox").text
    assert "Puts off all 3 that wait for you here." in panel
    assert _press(client, epic, panel, "own").status_code == 200
    assert set(app.state.control_db.work_dates()) == {epic.work_id, *parts}
    assert _ids(app.state.work_overview.overview.front.needs_you) == []


@pytest.mark.browser
@pytest.mark.asyncio
async def test_every_inbox_card_has_a_later_button(tmp_path, monkeypatch):
    """An issue no agent works on, and a Work whose chat stopped (#6113): Later shows on the
    shut card, opens only the times, and the card opened by its head has one Later."""
    from conftest import async_playwright
    from test_web import _live_server
    from test_work_actions import _no_overflow
    from test_work_ui import UNSTARTED, _add, _browser_app, _hold

    from agentdeck.work import WorkRef

    stopped = WorkRef("eerovil/agentdeck", 2170)
    app = _browser_app(tmp_path, UNSTARTED)
    _add(app, "claude_code:test:stopped", stopped)
    _hold(app, stopped)
    monkeypatch.setattr(gh_cli, "run_once", _NoGh())
    await app.state.work_overview.refresh()
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async def shot(name):
        if shots:
            await page.screenshot(path=str(Path(shots) / f"issue-6113-{name}.png"))

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 360, "height": 740}, service_workers="block"
        )
        await page.goto(base + "/inbox")
        await page.wait_for_function("window.htmx")
        await shot("all-shut")
        cards = page.locator("article.ib-card")
        assert await cards.count() == 2
        assert await page.locator("[data-fr-later-card]:visible").count() == 2
        for work in (UNSTARTED, stopped):
            card = page.locator(f'article.ib-card[data-work-id="{work.work_id}"]')
            later = card.locator("[data-fr-later-card]")
            await card.locator("a.fr-body").click()
            await card.locator("[data-fr-later-open]").wait_for()
            assert not await later.is_visible()
            await shot(f"{work.number}-head")
            await card.locator("a.fr-body").click()
            before = await later.bounding_box()
            await later.click()
            picks = card.locator(".fr-later-pick")
            await picks.first.wait_for()
            assert await card.locator("[data-fr-later-open], .fr-later-parts").count() == 0
            after = await later.bounding_box()
            assert (after["width"], after["height"]) == (before["width"], before["height"])
            await _no_overflow(page, 360)
            await shot(f"{work.number}-times")
            await picks.nth(1).click()
            await card.locator("[data-fr-panel]").wait_for(state="detached")
            assert work.work_id in app.state.control_db.work_dates()
        await shot("all-done")
        front = app.state.work_overview.overview.front
        assert _ids(front.needs_you) == []
        assert {UNSTARTED.work_id, stopped.work_id} <= set(_ids(front.parked))
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_an_epics_later_on_a_phone(tmp_path, monkeypatch):
    from conftest import async_playwright
    from test_web import _live_server
    from test_work_actions import _no_overflow

    app, epic, parts = _epic_deck(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 360, "height": 740}, service_workers="block"
        )
        await page.goto(base + "/inbox")
        await page.wait_for_function("window.htmx")
        card = page.locator(f'article.ib-card[data-work-id="{epic.work_id}"]')
        later = card.locator("[data-fr-later-card]")
        if shots:
            await page.screenshot(path=str(Path(shots) / "issue-6113-shut.png"))
        await later.click()
        picks = card.locator(".fr-later-pick")
        await picks.first.wait_for()
        times = await card.locator("[data-fr-later-at]").all_text_contents()
        assert times[1:] == ["08:00", "08:00"] and len(times[0]) == 5
        assert await card.locator(".fr-later-parts li").count() == 2
        await _no_overflow(page, 360)
        if shots:
            await page.screenshot(path=str(Path(shots) / "issue-6113-open.png"))
        # A second tap shuts it; the page stays on the Inbox.
        await later.click()
        assert await picks.count() == 0 and await later.get_attribute("aria-expanded") == "false"
        await later.click()
        await picks.nth(1).click()
        await page.wait_for_function(
            "(getComputedStyle(document.querySelector('.ib-card .ib-age'), '::before').content"
            " || '').includes('Put off')"
        )
        assert await card.locator("[data-fr-panel]").count() == 0
        assert await page.evaluate("location.pathname") == "/inbox"
        assert set(app.state.control_db.work_dates()) == parts
        if shots:
            await page.screenshot(path=str(Path(shots) / "issue-6113-done.png"))
        await browser.close()
