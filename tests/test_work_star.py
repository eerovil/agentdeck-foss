"""A starred Work (#3116, #4121) and the other marks its front-page row carries (#5039)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_work_actions import _Gh
from test_work_ui import WORK, _app

from agentdeck import gh_cli
from agentdeck.work_overview import work_href


def _deck(tmp_path, monkeypatch, *, labels=None, gh=None):
    """A Work read through the deck's own cached issue record."""
    from test_work_ui import _add

    from agentdeck.web import routes_works

    app = _app(tmp_path)
    record = {"title": "Star me", "state": "open", "is_pr": False, "comments": 1}
    if labels is not None:
        record["labels"] = labels
    app.state.issues.cached_issues = lambda refs: {(WORK.repository, WORK.number): record}
    _add(app, "claude_code:test:worker", WORK, thinking=True)
    gh = gh or _Gh((0, b"", b""))
    monkeypatch.setattr(gh_cli, "run_once", gh)
    monkeypatch.setattr(routes_works.shutil, "which", lambda name: "/usr/bin/gh")
    return app, record, gh


@pytest.fixture
def agent_deck(tmp_path, monkeypatch):
    """``_deck`` with the ownership label, built as a fixture so the per-test time cap
    (#3053) charges the test body only, not the app build (#5515)."""
    return _deck(tmp_path, monkeypatch, labels=["agent"])


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


@pytest.mark.asyncio
async def test_star_on_the_work_page_marks_the_work_everywhere(agent_deck):
    """#3116: Star sits on the Work page's status line; a starred Work shows a star on its
    front-page row, and the page then offers Unstar."""
    app, _record, _gh = agent_deck
    client = _client(app)
    page = client.get(work_href(WORK.work_id)).text
    assert 'data-work-star="star"' in page and "fr-star" not in page

    pressed = client.post(work_href(WORK.work_id) + "/star", data={"action": "star"})
    assert pressed.status_code == 200 and "Starred" in pressed.text
    assert app.state.control_db.starred_works() == {WORK.work_id}
    front = (await app.state.work_overview.current()).front
    (card,) = [row.card for row in (*front.needs_you, *front.active, *front.waiting)]
    assert card.starred
    home = client.get("/", params={"chats": "0"}).text
    assert 'class="fr-star"' in home
    # In Starred above every other group (#4121), and in its own group too (#4745).
    assert home.index('id="works-starred"') < home.index(f'data-work-id="{WORK.work_id}"')
    assert home.index(f'data-work-id="{WORK.work_id}"') < home.index('id="works-needs_answer"')
    # Its page was opened above, so Recently opened lists it as well (#4962).
    assert home.count(f'data-work-id="{WORK.work_id}"') == 3
    # In the headline too, not only in the ⋯ panel (#6070).
    page = client.get(work_href(WORK.work_id)).text
    status = page.split('id="work-status"', 1)[1].split("</section>", 1)[0]
    assert 'data-work-star="unstar"' in status

    assert client.post(work_href(WORK.work_id) + "/star", data={"action": "x"}).status_code == 422
    client.post(work_href(WORK.work_id) + "/star", data={"action": "unstar"})
    assert app.state.control_db.starred_works() == frozenset()


@pytest.mark.asyncio
async def test_steps_left_for_a_person_show_as_a_count_on_the_front_page_row(agent_deck):
    """#5039, the owner's pick B: steps its agent left for a person show as a ✋ count before
    the row's title, the row keeps its place, and the Work page is unchanged. Apart from the
    star test above, which together with it came too close to the 1 s per-test cap (#5515);
    the Work is starred here as it was there."""
    app, record, _gh = agent_deck
    client = _client(app)
    app.state.control_db.star_work(WORK.work_id)
    assert app.state.control_db.set_person_steps(
        WORK.work_id, "chat-1", ["sudo rpm-ostree cleanup -r", "sudo flatpak uninstall"], ["Ok?"]
    )
    await app.state.work_overview.refresh()
    front = (await app.state.work_overview.current()).front
    (card,) = [row.card for row in (*front.needs_you, *front.active, *front.waiting)]
    assert (card.for_person, card.for_person_count) == ("2 steps, 1 question", 3)
    home = client.get("/", params={"chats": "0"}).text
    assert 'class="fr-person"' in home and "✋3<" in home
    assert 'aria-label="2 steps, 1 question for you"' in home
    assert "fr-person" not in client.get(work_href(WORK.work_id)).text
    assert app.state.control_db.set_person_steps(WORK.work_id, "chat-1", [], [])
    await app.state.work_overview.refresh()
    assert 'class="fr-person"' not in client.get("/", params={"chats": "0"}).text
    # A finished Work keeps what its agent left, until it is answered or removed (#6393).
    assert app.state.control_db.set_person_steps(WORK.work_id, "chat-1", ["login"], [])
    record.update(state="closed", closedAt="2026-12-03T05:00:00Z")
    await app.state.work_overview.refresh()
    assert 'class="fr-person"' in client.get("/", params={"chats": "0"}).text


@pytest.mark.asyncio
async def test_a_question_asked_while_its_chat_works_counts_and_shows(agent_deck, monkeypatch):
    """#6045: an agent asked and carried on. The Work stays in Working, its row's ✋ counts the
    open questions with the stored ones, and its page shows the box; both go when answered."""
    from agentdeck.models import (
        OPEN_QUESTIONS_PREFIX,
        InteractionQuestion,
        PendingInteraction,
    )
    from agentdeck.providers import PROVIDERS

    app, _record, _gh = agent_deck
    client = _client(app)
    questions = tuple(InteractionQuestion(f"r.{n}", "Scope", f"Ask {n}?") for n in range(2))
    box = PendingInteraction(
        id=OPEN_QUESTIONS_PREFIX + "x", kind="question", thread_id="worker", turn_id=None,
        title="Claude is asking", questions=questions,
    )
    pending = [box]
    monkeypatch.setattr(
        PROVIDERS["claude_code"], "pending_interaction", lambda account, session: pending[0]
    )
    app.state.control_db.set_person_steps(WORK.work_id, "chat-1", ["login"], [])

    async def row():
        await app.state.work_overview.refresh()
        front = (await app.state.work_overview.current()).front
        (found,) = front.active
        assert not front.needs_you
        return found.card.for_person, found.card.for_person_count

    assert await row() == ("1 step, 2 questions", 3)
    page = client.get(work_href(WORK.work_id)).text
    assert "data-wd-questions" in page and "worker:r.0" in page
    assert "A question below, while it works on" in page and "Nothing needed" not in page
    boxes = client.get(work_href(WORK.work_id) + "/questions").text
    assert "Ask 0?" in boxes and "Ask 1?" in boxes
    # A permission prompt is no question.
    pending[0] = replace(box, kind="permission")
    assert await row() == ("1 step", 1)
    pending[0] = None
    assert await row() == ("1 step", 1)
    assert "data-wd-questions" not in client.get(work_href(WORK.work_id)).text


@pytest.mark.asyncio
async def test_a_work_cannot_be_paused_and_a_paused_label_changes_nothing(agent_deck):
    """#5707: pausing a Work was removed. A ``paused`` label left on an issue is an ordinary
    label, the front page has no Paused group, and a page open since before is refused."""
    app, record, gh = agent_deck
    client = _client(app)
    record["labels"] = ["agent", "paused"]
    await app.state.work_overview.refresh()
    overview = await app.state.work_overview.current()
    assert [row.card.work_id for row in overview.front.active] == [WORK.work_id]

    page = client.get(work_href(WORK.work_id)).text
    home = client.get("/", params={"chats": "0"}).text
    for html in (page, home):
        assert 'value="pause"' not in html and 'value="resume"' not in html
    assert 'id="works-parked"' in home and "works-paused" not in home
    for action in ("pause", "resume"):
        refused = client.post(
            work_href(WORK.work_id) + "/action",
            data={"action": action, "action_id": f"press-{action}"},
        )
        assert refused.status_code == 422
    assert gh.calls == []


@pytest.mark.asyncio
async def test_a_star_moves_the_row_whole_between_parts_on_a_live_stream(tmp_path, monkeypatch):
    """#4121: a stream holds rows per part, so a row a star moves comes whole in its new part,
    both ways: a placeholder there would find no row to keep."""
    from agentdeck.web.work_view import RowRenders, render_work_front

    app, _record, _gh = _deck(tmp_path, monkeypatch, labels=["agent"])
    service, stars = app.state.work_overview, app.state.control_db
    sent: dict = {}
    renders = RowRenders()

    async def pushed():
        await service.refresh()
        overview = await service.current()
        return {
            part: render_work_front(app.state.templates, overview, part, renders=renders, sent=sent)
            for part in ("starred", "active")
        }

    def whole(html):
        return f'data-work-id="{WORK.work_id}"' in html and "data-work-same" not in html

    def absent(html):
        return f'data-work-id="{WORK.work_id}"' not in html

    first = await pushed()
    assert whole(first["active"]) and absent(first["starred"])

    stars.star_work(WORK.work_id)
    moved = await pushed()
    # Now in both (#4745): Starred gets the row whole, Working now already holds it.
    assert whole(moved["starred"]) and not absent(moved["active"])
    assert "data-work-same" in (await pushed())["starred"]

    stars.star_work(WORK.work_id, starred=False)
    back = await pushed()
    assert whole(back["active"]) and absent(back["starred"])


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_star_lists_the_row_in_starred_too_live_on_a_phone(tmp_path, monkeypatch):
    """#4121: an open page follows a star with no reload, at a phone's width."""
    from conftest import async_playwright
    from test_web import _live_server

    app, _record, _gh = _deck(tmp_path, monkeypatch, labels=["agent"])
    service, stars = app.state.work_overview, app.state.control_db
    await service.refresh()
    row = f'article[data-work-id="{WORK.work_id}"]'
    rows_outside_created = (
        "sel => [...document.querySelectorAll(sel)]"
        ".filter(el => !el.closest('[data-front-created]')).length"
    )

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(base + "/?chats=0")
        await page.locator(f"#works {row}").wait_for(timeout=15000)
        assert await page.locator('[data-front-group="starred"]').count() == 0

        stars.star_work(WORK.work_id)
        await service.refresh()
        await page.locator(f"#works-starred {row}").wait_for(timeout=15000)
        # In Starred and still in its own group (#4745). Recently created (#5064) loads its own
        # copies when it scrolls into view, which a short phone page does at once; not counted.
        await page.wait_for_function(rows_outside_created + " === 2", arg=row)
        assert await page.locator(f"#works {row}").count() == 1
        assert await page.locator("#works-starred .fr-group-count").inner_text() == "1"
        width = "document.documentElement.scrollWidth"
        assert await page.evaluate(width) <= 390

        stars.star_work(WORK.work_id, starred=False)
        await service.refresh()
        await page.locator(f"#works {row}").wait_for(timeout=15000)
        await page.wait_for_function(rows_outside_created + " === 1", arg=row)
        assert await page.locator('[data-front-group="starred"]').count() == 0
        await browser.close()


