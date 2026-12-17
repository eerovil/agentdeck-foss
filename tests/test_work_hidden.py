"""Hidden Works (#2238): Hide takes a Work out of Needs you until something new happens.

Hide is this deck's own display preference. It never writes to GitHub or the board, it
suppresses Needs you only, and it lasts until the source issue gets any new comment. Missing
data never brings a Work back by itself.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from agentdeck import gh_cli
from agentdeck.work_hidden import (
    HiddenWork,
    asked_now,
    issue_comments,
    soonest_until,
    still_hidden,
)
from agentdeck.work_overview import work_href

# --- the rule ------------------------------------------------------------------------------------


def _hidden(comments=3) -> HiddenWork:
    return HiddenWork("github_issue:eerovil/agentdeck#2147", "2026-09-26T10:00:00+00:00", comments)


def test_any_newer_comment_ends_a_hide_and_nothing_else_about_comments_does():
    hidden = _hidden(comments=3)

    assert still_hidden(hidden, 3)
    assert not still_hidden(hidden, 4)
    # A deleted comment is not a new one, and an unknown count is not a change.
    assert still_hidden(hidden, 2)
    assert still_hidden(hidden, None)
    # Hidden before the count was known: nothing to compare it with yet.
    assert still_hidden(_hidden(comments=None), 9)


def test_a_chat_carried_on_after_the_archive_ends_it_and_one_before_does_not():
    """#2357: ``continued`` later than ``hidden_at`` brings an archived finished Work back."""
    from datetime import UTC, datetime

    hidden = _hidden()
    at = datetime(2026, 9, 26, 10, 0, tzinfo=UTC)

    assert still_hidden(hidden, 3, None)
    assert still_hidden(hidden, 3, at.replace(hour=9))
    assert still_hidden(hidden, 3, at)
    assert not still_hidden(hidden, 3, at.replace(minute=1))
    # An unreadable hide time keeps the hide rather than guessing.
    assert still_hidden(replace(hidden, hidden_at="soon"), 3, at.replace(hour=11))


def test_a_put_off_ends_at_its_time_or_on_a_question_it_was_not_put_off_for():
    """Later (#5341): ``until`` ends it by itself; a new question id ends it early, an
    answered one does not, and nothing unreadable or unknown ends it."""
    from datetime import UTC, datetime, timedelta

    at = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
    later = replace(
        _hidden(),
        until=(at + timedelta(hours=3)).isoformat(),
        questions=frozenset({"chat-a:q1", "chat-a:q2"}),
    )

    assert later.until_time() == at + timedelta(hours=3)
    assert still_hidden(later, 3, now=at, asked=frozenset({"chat-a:q1", "chat-a:q2"}))
    assert not still_hidden(later, 3, now=at + timedelta(hours=3))
    # One of two answered (its box's own id changes too): the put-off holds.
    assert still_hidden(later, 3, now=at, asked=frozenset({"chat-a:q2"}))
    assert still_hidden(later, 3, now=at, asked=frozenset())
    assert not still_hidden(later, 3, now=at, asked=frozenset({"chat-a:q2", "chat-a:q3"}))
    # What ended a plain hide still ends it early.
    assert not still_hidden(later, 4, now=at)
    # Unreadable or naive times and no stored questions compare nothing.
    for until in ("soon", "2026-12-12T15:00:00", None):
        assert still_hidden(
            replace(later, until=until, questions=None), 3, now=at, asked=frozenset({"x"})
        )
    assert soonest_until(
        [later, replace(later, until=(at - timedelta(hours=1)).isoformat()), _hidden()], at
    ) == at + timedelta(hours=3)
    assert soonest_until([_hidden()], at) is None


def test_the_questions_a_work_asks_are_named_one_by_one():
    """Each open question on its own, and the question the Work's chat ended its reply on."""
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from agentdeck.work_derived import ASKED_IN_CHAT
    from agentdeck.work_overview import WorkAttention

    at = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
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
    card = SimpleNamespace(attention=(asking, done), derived=None, chat_key="chat-a")
    assert asked_now(card) == {"chat-a:q1", "chat-a:q2"}
    card.derived = SimpleNamespace(kind=ASKED_IN_CHAT, at=at)
    assert asked_now(card) == {"chat-a:q1", "chat-a:q2", f"asked:chat-a:{at.isoformat()}"}
    assert asked_now(SimpleNamespace()) == frozenset()

    # A question known only from the chat's text is named by it, so a different one is new.
    from agentdeck.web.work_view import _open_question

    insight = SimpleNamespace(session_key="chat-c")
    state = SimpleNamespace(open_question_for=lambda key: None)
    ids = _open_question(state, None, insight, SimpleNamespace(question="Which one?"))[-1]
    assert ids == ("text:chat-c:Which one?",)
    assert _open_question(state, None, insight, SimpleNamespace(question=""))[-1] == ()


@pytest.mark.parametrize(
    ("record", "count"),
    [
        ({"comments": 4}, 4),
        ({"comments": 0}, 0),
        ({}, None),
        (None, None),
        ({"comments": True}, None),
        ({"comments": -1}, None),
        ({"comments": "4"}, None),
    ],
)
def test_the_comment_count_is_read_only_when_it_is_a_count(record, count):
    assert issue_comments(record) == count


# --- the store -----------------------------------------------------------------------------------


def test_a_hide_is_durable_idempotent_and_brought_back_by_delete(tmp_path):
    from agentdeck.db import Db

    db = Db(tmp_path / "control.sqlite3")
    work_id = "github_issue:eerovil/agentdeck#2147"

    assert db.hide_work(work_id, None) and db.hide_work(work_id, None)
    db.note_hidden_comments(work_id, 5)
    db.note_hidden_comments(work_id, 7)  # never raised: a higher count ends the hide instead
    (hidden,) = Db(tmp_path / "control.sqlite3").hidden_works().values()
    assert (hidden.work_id, hidden.comments) == (work_id, 5)
    db.note_hidden_comments(work_id, 4)  # a deleted comment lowers the baseline
    assert db.hidden_works()[work_id].comments == 4
    assert db.unhide_work(work_id) and db.unhide_work(work_id)
    assert db.hidden_works() == {}


def test_a_put_off_writes_only_over_the_hide_its_press_saw(tmp_path):
    """Later (#5341): a press from an older view never overwrites a newer choice, and a pass
    holding an old row ends or lowers only that row."""
    from types import SimpleNamespace

    from agentdeck.db import Db

    db = Db(tmp_path / "control.sqlite3")
    work_id = "github_issue:eerovil/agentdeck#2147"
    until = "2026-12-13T06:00:00+00:00"

    assert db.put_off_work(work_id, until, ["b", "a", "a"], 3, "") is True
    first = db.hidden_works()[work_id]
    assert (first.until, first.questions, first.comments) == (until, {"a", "b"}, 3)
    # A second press that saw no hide, or an older one, changes nothing.
    assert db.put_off_work(work_id, "2026-12-14T06:00:00+00:00", [], 3, "") is False
    assert db.put_off_work(work_id, "2026-12-14T06:00:00+00:00", [], 3, "old") is False
    assert db.hidden_works()[work_id] == first
    # A pass that read an older hide neither lowers nor ends this one.
    db.note_hidden_comments(work_id, 1, "old")
    db.unhide_work(work_id, "old")
    assert db.hidden_works()[work_id] == first
    db.note_hidden_comments(work_id, 2, first.hidden_at)
    assert db.hidden_works()[work_id].comments == 2
    # A press over the hide it saw replaces it; a plain Hide over it has no time.
    assert db.put_off_work(work_id, "2026-12-14T06:00:00+00:00", [], 2, first.hidden_at)
    assert db.hidden_works()[work_id].questions == frozenset()
    assert db.hide_work(work_id, 2)
    plain = db.hidden_works()[work_id]
    assert (plain.until, plain.questions) == (None, None)
    assert db.unhide_work(work_id, plain.hidden_at) and db.hidden_works() == {}
    # A parent's hide a child ends (#3622) ends only as this pass read it.
    from agentdeck.web.work_view import _end_hides

    db.put_off_work(work_id, until, [], None, "")
    app = SimpleNamespace(state=SimpleNamespace(control_db=db))
    ended = frozenset({work_id})
    assert _end_hides(app, ended, ended, {work_id: "old"}) == frozenset()
    assert work_id in db.hidden_works()
    _end_hides(app, ended, ended, {work_id: db.hidden_works()[work_id].hidden_at})
    assert db.hidden_works() == {}
    # An unreadable question list is no list: nothing is compared.
    db.put_off_work(work_id, until, [], None, "")
    with db._conn:
        db._conn.execute("UPDATE work_hidden SET questions = 'nope'")
    assert db.hidden_works()[work_id].questions is None


# --- through the deck ----------------------------------------------------------------------------


class _NoGh:
    """Hide and Bring back never call GitHub."""

    calls = 0

    async def __call__(self, *args, **kwargs):
        type(self).calls += 1
        raise AssertionError("a visibility change must not call gh")


def _deck(tmp_path, monkeypatch, *, comments=1):
    """A real Needs retry Work — its chat stopped — read through the deck's issue record."""
    from test_work_ui import WORK, _add, _app, _attention, _board, _insight

    app = _app(tmp_path, board=_board())
    _attention(app, _insight(_add(app, "claude_code:test:worker", WORK), "stalled"))
    record = {"comments": comments}
    app.state.issues.cached_issues = lambda refs: {
        (WORK.repository, WORK.number): {
            "title": "Hide me",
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
async def test_hide_moves_a_work_from_needs_you_to_hidden_and_writes_nothing_else(
    tmp_path, monkeypatch
):
    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    before = await app.state.work_overview.current()
    assert _ids(before.front.needs_you) == [WORK.work_id]
    # The Inbox page (#5349) lists it as a card under its kind, counted in its heading and
    # in the top bar's link; the rest of the deck is a row of count chips.
    inbox = client.get("/inbox").text
    assert 'article class="fr ib-card' in inbox and f'data-work-id="{WORK.work_id}"' in inbox
    assert 'data-inbox-count sse-swap="works-inbox-count" hx-swap="innerHTML">1<' in inbox
    assert 'sse-connect="/events?view=works-inbox"' in inbox
    assert 'class="ib-group" data-key="group:' in inbox and "Nothing needs you" not in inbox
    assert 'class="inbox-nav-link" href="/inbox" data-needs="1"' in inbox
    assert 'class="ib-rest"' in inbox and 'href="/"' in inbox

    response = _visibility(client, "hide")

    assert response.status_code == 200 and 'data-wd-receipt="sent"' in response.text
    after = app.state.work_overview.overview  # the press rebuilt it
    assert _ids(after.front.needs_you) == [] and _ids(after.front.hidden) == [WORK.work_id]
    (hidden,) = app.state.control_db.hidden_works().values()
    assert hidden.comments == 1
    front = client.get("/", params={"chats": "0"}).text
    assert "data-hidden-link" in front and "Hidden (1)" in front
    listed = client.get("/works", params={"view": "hidden"}).text
    assert f'data-work-id="{WORK.work_id}"' in listed and 'value="unhide"' in listed
    assert 'data-hidden-count sse-swap="works-hidden-count" hx-swap="innerHTML">1<' in listed
    # The list and its count follow the overview's stream (#3228).
    assert 'sse-connect="/events?view=works-hidden"' in listed
    page = client.get(work_href(WORK.work_id)).text
    assert "data-work-hidden" in page and 'value="hide"' not in page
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

    assert _visibility(client, "hide").status_code == 200
    pushed = await _until(stream, "event: works-inbox\n")
    assert "event: works-inbox-count\ndata: 0\n" in pushed
    assert 'data-key="empty"' in pushed
    await stream.aclose()


@pytest.fixture
async def open_work_page(tmp_path, monkeypatch):
    """Start on the Work page so cold app and template setup precede the presses (#5618)."""
    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    await app.state.work_overview.current()
    page = client.get(work_href(WORK.work_id))
    assert page.status_code == 200 and 'value="hide"' in page.text
    return app, client


def test_bring_back_returns_it_and_a_replay_of_either_is_harmless(open_work_page):
    from test_work_ui import WORK

    app, client = open_work_page
    for _ in range(2):
        assert _visibility(client, "hide").status_code == 200
        front = app.state.work_overview.overview.front
        assert _ids(front.hidden) == [WORK.work_id] and not front.needs_you

    for _ in range(2):
        assert _visibility(client, "unhide").status_code == 200
        front = app.state.work_overview.overview.front
        assert _ids(front.needs_you) == [WORK.work_id] and not front.hidden
        assert app.state.control_db.hidden_works() == {}

    page = client.get(work_href(WORK.work_id))
    assert page.status_code == 200 and "data-work-hidden" not in page.text


@pytest.mark.asyncio
async def test_a_new_comment_brings_it_back(tmp_path, monkeypatch):
    from test_work_ui import WORK

    app, record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    await app.state.work_overview.current()
    _visibility(client, "hide")

    record["comments"] = 2
    await app.state.work_overview.refresh()

    assert _ids(app.state.work_overview.overview.front.needs_you) == [WORK.work_id]
    assert app.state.control_db.hidden_works() == {}  # expired, not only ignored


@pytest.mark.asyncio
async def test_missing_data_never_brings_it_back(tmp_path, monkeypatch):
    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    await app.state.work_overview.current()
    _visibility(client, "hide")

    app.state.issues.cached_issues = lambda refs: {}  # the issue record is gone for now
    await app.state.work_overview.refresh()

    assert _ids(app.state.work_overview.overview.front.hidden) == [WORK.work_id]
    assert len(app.state.control_db.hidden_works()) == 1


@pytest.mark.asyncio
async def test_a_hide_taken_without_a_count_records_the_first_count_seen(tmp_path, monkeypatch):
    from test_work_ui import WORK

    app, record = _deck(tmp_path, monkeypatch)
    del record["comments"]  # a record cached before it carried the count
    client = _client(app)
    await app.state.work_overview.current()
    _visibility(client, "hide")

    record["comments"] = 4
    await app.state.work_overview.refresh()
    assert _ids(app.state.work_overview.overview.front.hidden) == [WORK.work_id]
    assert app.state.control_db.hidden_works()[WORK.work_id].comments == 4

    record["comments"] = 5
    await app.state.work_overview.refresh()
    assert _ids(app.state.work_overview.overview.front.needs_you) == [WORK.work_id]


def test_hide_suppresses_needs_you_only(tmp_path):
    """A hidden Work that is Active or finished shows there: Hide is about Needs you alone."""
    from test_work_attention import _derived, _work

    from agentdeck.work_story import front_row, front_sections

    running = replace(
        _work(derived=_derived("working")), work_id="github_issue:eerovil/agentdeck#6"
    )
    parked = _work(derived=_derived("question"))
    rows = [front_row(running, current=True), front_row(parked, current=True)]
    assert [row.section for row in rows] == ["active", "needs_you"]

    shown = front_sections(rows, hidden={running.work_id})
    assert _ids(shown.active) == [running.work_id] and shown.hidden == ()
    assert _ids(shown.needs_you) == [parked.work_id]

    put_away = front_sections(rows, hidden={running.work_id, parked.work_id})
    assert _ids(put_away.needs_you) == [] and _ids(put_away.hidden) == [parked.work_id]
    assert _ids(put_away.active) == [running.work_id]


@pytest.mark.parametrize(
    ("data", "status", "text"),
    [({"action": "remove"}, 422, "not a visibility action"), ({}, 422, "not a visibility action")],
)
def test_an_unknown_visibility_action_is_refused(tmp_path, monkeypatch, data, status, text):
    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    response = _client(app).post(work_href(WORK.work_id) + "/visibility", data=data)

    assert response.status_code == status and text in response.text
    assert app.state.control_db.hidden_works() == {}


def test_a_finished_work_is_archived_off_recently_finished(tmp_path, monkeypatch):
    """#2254: Archive on a finished row is the same deck-only hide."""
    from datetime import UTC, datetime, timedelta

    from test_work_ui import WORK, _closed

    app, _record = _deck(tmp_path, monkeypatch)
    _closed(app, {WORK.number: datetime.now(UTC) - timedelta(hours=1)})
    assert _client(app).get(work_href(WORK.work_id)).status_code == 200

    response = _visibility(_client(app), "hide")

    assert response.status_code == 200 and "Archived from Recently finished" in response.text
    assert WORK.work_id in app.state.control_db.hidden_works()


@pytest.mark.parametrize(
    "headers",
    [{"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}],
    ids=["origin", "fetch-site"],
)
def test_a_cross_site_visibility_change_is_refused(tmp_path, monkeypatch, headers):
    app, _record = _deck(tmp_path, monkeypatch)

    response = _visibility(_client(app), "hide", **headers)

    assert response.status_code == 403 and app.state.control_db.hidden_works() == {}


# --- in the browser ------------------------------------------------------------------------------


@pytest.mark.browser
@pytest.mark.asyncio
async def test_hide_then_bring_back_on_a_phone(tmp_path, monkeypatch):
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
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/")
        row = page.locator(f'#works-needs_retry [data-work-id="{WORK.work_id}"]')
        await row.wait_for()
        await page.wait_for_function("() => window.__sseOpen === true")
        # Hide is on the Work page with every other action (#2254); the row only opens it.
        await page.goto(base + work_href(WORK.work_id))
        await page.wait_for_load_state("load")  # htmx has wired the form
        await page.locator('#work-status .wd-op [data-front-action="hide"]').click()
        await page.locator('#work-action-result [data-wd-receipt="sent"]').wait_for()
        await page.goto(base + "/")
        link = page.locator("#works-parked [data-hidden-link]")
        await link.wait_for()
        assert "Hidden (1)" in await link.text_content()
        await _no_overflow(page, 320)
        # On a wide screen the link keeps its column (#5131), even while a project tab hides
        # Parked's header for rows elsewhere.
        await page.set_viewport_size({"width": 1280, "height": 800})
        await page.locator("main > .front-cols").wait_for(state="attached")
        assert await link.is_visible()
        # Added, measured and taken away in one step: a live push to Parked between steps
        # redraws its rows by key and drops this unkeyed header (#5175).
        assert await page.evaluate("""() => {
          const parked = document.getElementById('works-parked');
          parked.insertAdjacentHTML(
            'afterbegin', '<h3 class="fr-group" data-front-group="parked" hidden>Parked</h3>');
          const head = parked.firstElementChild;
          const shown = parked.querySelector('[data-hidden-link]');
          const box = shown.getBoundingClientRect();
          const visible = box.width > 0 && box.height > 0
            && getComputedStyle(shown).visibility !== 'hidden';
          head.remove();
          return visible;
        }""")
        await page.set_viewport_size({"width": 320, "height": 640})
        await page.wait_for_function("!document.querySelector('.front-cols')")

        await link.click()
        hidden = page.locator(f'#works-hidden [data-work-id="{WORK.work_id}"]')
        await hidden.wait_for()
        await _no_overflow(page, 320)
        await page.wait_for_load_state("load")  # htmx has wired the form
        await hidden.locator('[data-front-action="unhide"]').click()
        await page.locator('#work-action-result [data-wd-receipt="sent"]').wait_for()

        await page.goto(base + "/")
        await page.locator(f'#works-needs_retry [data-work-id="{WORK.work_id}"]').wait_for()
        assert await page.locator("#works-parked [data-hidden-link]").count() == 0
        assert app.state.control_db.hidden_works() == {} and _NoGh.calls == 0

        # Later (#5341): the open Inbox card (#5349) offers three times on the phone's own
        # clock; a pick puts it off and the Hidden list says when it comes back. The Work has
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
        hide = app.state.control_db.hidden_works()[WORK.work_id]
        assert hide.until is not None and hide.questions == frozenset()

        await page.goto(base + "/works?view=hidden")
        back = page.locator(f'#works-hidden [data-work-id="{WORK.work_id}"] .fr-back')
        await back.wait_for()
        assert (await back.text_content()).startswith("Back ")
        await _no_overflow(page, 320)
        if shots:
            await page.screenshot(path=str(Path(shots) / "issue-5341-later-hidden.png"))
        assert _NoGh.calls == 0
        await browser.close()


@pytest.mark.asyncio
async def test_a_comment_after_a_deleted_one_still_brings_it_back(tmp_path, monkeypatch):
    """3 at Hide, one deleted (2), one new (3 again): that new comment still counts."""
    from test_work_ui import WORK

    app, record = _deck(tmp_path, monkeypatch, comments=3)
    client = _client(app)
    await app.state.work_overview.current()
    _visibility(client, "hide")

    record["comments"] = 2
    await app.state.work_overview.refresh()
    assert _ids(app.state.work_overview.overview.front.hidden) == [WORK.work_id]
    assert app.state.control_db.hidden_works()[WORK.work_id].comments == 2

    record["comments"] = 3
    await app.state.work_overview.refresh()
    assert _ids(app.state.work_overview.overview.front.needs_you) == [WORK.work_id]
    assert app.state.control_db.hidden_works() == {}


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
    Hidden list says when it comes back, a replay writes nothing, the refresher wakes at the
    time, and a passed time brings it back."""
    from datetime import UTC, datetime, timedelta

    from test_work_ui import WORK

    app, _record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    await app.state.work_overview.current()
    panel = client.get(work_href(WORK.work_id) + "/inbox").text
    assert 'name="action" value="later"' in panel and 'name="asked" value="[]"' in panel
    assert 'name="seen" value=""' in panel and "data-fr-later-open" in panel

    # Refused before anything is written: a time Later does not offer. A question the row
    # never showed: the owning chat's box test below.
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    far = (datetime.now(UTC) + timedelta(days=9)).isoformat()
    assert _later(client, until=past, action_id="p").status_code == 422
    assert _later(client, until=far, action_id="f").status_code == 422
    assert _later(client, until="2026-12-13T08:00:00", action_id="n").status_code == 422
    assert app.state.control_db.hidden_works() == {}

    # One the row showed was answered meanwhile: nothing new, so it is put off for what the
    # row showed.
    until = datetime.now(UTC) + timedelta(hours=3)
    response = _later(client, until=until.isoformat(), asked='["chat:x:text:4"]')
    assert response.status_code == 200 and "Put off until" in response.text
    overview = app.state.work_overview.overview
    assert _ids(overview.front.hidden) == [WORK.work_id] and _ids(overview.front.needs_you) == []
    assert overview.hidden_until == until
    assert app.state.work_overview._work_deadline <= until
    hidden = app.state.control_db.hidden_works()[WORK.work_id]
    assert hidden.questions == {"chat:x:text:4"} and hidden.comments == 1
    listed = client.get("/works", params={"view": "hidden"}).text
    assert f'data-work-back="{until.isoformat()}"' in listed and "Back " in listed

    # The return time is part of the row's revision: a later time on an otherwise unchanged
    # Work redraws its Hidden row from shared caches, never reuses the old HTML or a stub.
    from agentdeck.web.work_view import RowRenders, SentRows, render_work_front

    renders, sent = RowRenders(), SentRows()
    first = render_work_front(app.state.templates, overview, "hidden", renders=renders, sent=sent)
    assert f'data-work-back="{until.isoformat()}"' in first
    moved = until + timedelta(hours=2)
    row = replace(overview.front.hidden[0], back_at=moved)
    later = replace(overview, front=replace(overview.front, hidden=(row,)))
    second = render_work_front(app.state.templates, later, "hidden", renders=renders, sent=sent)
    assert f'data-work-back="{moved.isoformat()}"' in second and "data-work-same" not in second
    same = render_work_front(app.state.templates, later, "hidden", renders=renders, sent=sent)
    assert "data-work-same" in same

    # The same press again gets its first answer and writes nothing; a new press on a Work
    # that no longer needs you is refused (a press racing another write: the store test).
    again = _later(client, until=(until + timedelta(hours=1)).isoformat())
    assert again.status_code == 200 and again.text == response.text
    assert app.state.control_db.hidden_works()[WORK.work_id] == hidden
    stale = _later(client, seen=hidden.hidden_at, action_id="later-2")
    assert stale.status_code == 409 and "needs you" in stale.text
    assert app.state.control_db.hidden_works()[WORK.work_id] == hidden

    # Its time passes: the next pass brings it back and ends that hide.
    db = app.state.control_db
    with db._conn:
        db._conn.execute(
            "UPDATE work_hidden SET until = ?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
        )
    await app.state.work_overview.refresh()
    assert _ids(app.state.work_overview.overview.front.needs_you) == [WORK.work_id]
    assert app.state.control_db.hidden_works() == {}
    assert app.state.work_overview.overview.hidden_until is None
    assert _NoGh.calls == 0


@pytest.mark.asyncio
async def test_later_reads_the_owning_chats_own_box_on_a_pass_built_for_the_press(
    tmp_path, monkeypatch
):
    """#5341 review: a deck-run Work's Needs answer comes from its owning chat's box, Deckhand
    card or not. Later names that box's questions one by one, and decides on a pass built for
    the press: a question replaced before or after the press, one of two answered, a runtime
    that cannot say what it asks, and a Work that moved on since the last pass."""
    from test_work_ui import WORK

    import agentdeck.providers as providers
    import agentdeck.work_router as work_router
    from agentdeck.models import InteractionQuestion, PendingInteraction, open_questions_id
    from agentdeck.web import work_view

    app, _record = _deck(tmp_path, monkeypatch)
    worker = "claude_code:test:worker"
    monkeypatch.setattr(work_view, "_switched", lambda app, repository: True)
    monkeypatch.setattr(
        work_router,
        "owner_of_issue",
        lambda state, repo, number, projection=None: (worker, f"{repo}#{number}"),
    )

    def box(*ids):
        return PendingInteraction(
            open_questions_id(ids),
            "question",
            "t",
            None,
            "Pick",
            questions=tuple(InteractionQuestion(i, "", f"{i}?") for i in ids),
        )

    live = {"box": box("q1", "q2")}

    def ask(*ids):
        # A box change reaches the pass as a chat change, which rebuilds the Work's card.
        live["box"] = box(*ids)
        getattr(app.state, "work_card_cache", {}).clear()

    monkeypatch.setattr(
        providers,
        "pending_interaction_for",
        lambda session, accounts: live["box"] if session.key == worker else None,
    )
    client = _client(app)
    await app.state.work_overview.refresh()
    asked = json.dumps([f"{worker}:q1", f"{worker}:q2"])
    panel = client.get(work_href(WORK.work_id) + "/inbox").text
    assert f'name="asked" value="{asked.replace(chr(34), "&#34;")}"' in panel

    # Replaced before the press, the last pass still showing the old box: refused.
    ask("q3")
    replaced = _later(client, asked=asked, action_id="before")
    assert replaced.status_code == 409 and "asks something new" in replaced.text
    # A runtime that cannot say what it asks, over a complete last pass: refused.
    ask("q1", "q2")
    await app.state.work_overview.refresh()
    provider = providers.PROVIDERS["claude_code"]
    monkeypatch.setattr(provider, "interactions_unknown", lambda account: True)
    unknown = _later(client, asked=asked, action_id="unknown")
    assert unknown.status_code == 409 and "Could not check" in unknown.text
    monkeypatch.setattr(provider, "interactions_unknown", lambda account: False)
    # Moved on since the last pass (its chat works again): refused on the pass built
    # for the press.
    await app.state.work_overview.refresh()
    ask()
    live["box"] = None
    sessions = app.state.app_state.sessions
    stopped = sessions[worker]
    sessions[worker] = replace(stopped, thinking=True)
    working = _later(client, asked=asked, action_id="working")
    assert working.status_code == 409 and "needs you" in working.text
    assert app.state.control_db.hidden_works() == {}
    sessions[worker] = stopped
    ask("q1", "q2")

    response = _later(client, asked=asked, action_id="press")
    assert response.status_code == 200
    assert app.state.control_db.hidden_works()[WORK.work_id].questions == {
        f"{worker}:q1",
        f"{worker}:q2",
    }
    # One of the two answered (the box's own id changes): still put off.
    ask("q2")
    await app.state.work_overview.refresh()
    assert WORK.work_id in app.state.control_db.hidden_works()
    # Replaced after the press: back at once.
    ask("q3")
    await app.state.work_overview.refresh()
    assert app.state.control_db.hidden_works() == {}
    assert WORK.work_id in _ids(app.state.work_overview.overview.front.needs_you)
