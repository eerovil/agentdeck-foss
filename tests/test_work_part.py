"""A Work page's part of the pass over all Works, from the program that makes it (#6910).

Two apps over one database stand for the two programs; what one answers is packed, as on the
pair's connection. Names follow the Acceptance in the issue."""

from __future__ import annotations

import asyncio
import pickle
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_work_ui import OTHER, WORK, _add, _app, _board, _client

from agentdeck.pair_link import NotLive
from agentdeck.web import routes_works, work_view
from agentdeck.web.work_view import load_held_detail, load_work_detail, read_work_part
from agentdeck.work import WorkRef
from agentdeck.work_overview import work_href

CHAT = "claude_code:test:worker"


class Copy:
    """The page program's end of the connection."""

    def __init__(self, back) -> None:
        self.back, self.asked, self.error = back, [], None

    async def work_part(self, ref, **how):
        self.asked.append(how)
        if self.error:
            raise self.error
        return pickle.loads(pickle.dumps(await read_work_part(self.back, ref, **how)))


@pytest.fixture
def pair(tmp_path, monkeypatch):
    """``(background, page, gathered)``: ``gathered`` has the app of each reading of all Works."""
    gathered = []
    whole = work_view.gather_pass_off_loop

    async def gather(app, times=None):
        gathered.append(app)
        return await whole(app, times)

    monkeypatch.setattr(work_view, "gather_pass_off_loop", gather)
    apps = []
    for _ in range(2):
        app = _app(tmp_path, board=_board())
        record = {"title": "The issue", "state": "open", "is_pr": False}
        app.state.issues.cached_issues = lambda refs, record=record: {
            ref: record for ref in refs if ref[1] in (WORK.number, OTHER.number)
        }
        _add(app, CHAT, WORK, thinking=True)
        apps.append(app)
    back, page = apps
    page.state.page_copy = Copy(back)
    page.state.work_overview.refresh_soon = lambda **_: None  # the pair's asks for its passes
    return back, page, gathered


@pytest.mark.asyncio
async def test_a1_a_page_opens_from_the_background_programs_last_pass(pair):
    back, page, gathered = pair
    await back.state.work_overview.refresh()
    gathered.clear()
    shown = _client(page).get(work_href(WORK.work_id))
    assert shown.status_code == 200 and "The issue" in shown.text and "chat=1" in shown.text
    assert page.state.page_copy.asked == [{}] and gathered == []

    held = back.state.work_held_pass
    now = time.monotonic()
    back.state.work_held_pass = replace(held, began_s=now - work_view.HELD_PASS_S + 5)
    assert await load_held_detail(page, WORK) is not None
    back.state.work_held_pass = replace(held, began_s=now - work_view.HELD_PASS_S)
    assert await load_held_detail(page, WORK) is None
    assert _client(page).get(work_href(WORK.work_id)).status_code == 200
    assert gathered == [back], "a new reading is made there, not in the page program"


@pytest.mark.asyncio
async def test_a2_a_press_that_ends_after_the_pass_began_is_not_hidden_by_a_later_one(pair):
    back, page, _ = pair
    control = page.state.control_db
    await back.state.work_overview.refresh()
    held = back.state.work_held_pass
    for id in ("first", "second"):
        control.reserve_work_action(id, WORK.work_id, "later")
    control.settle_work_action("second", "done")
    back.state.work_held_pass = replace(held, began=datetime.now(UTC))
    assert await load_held_detail(page, WORK) is None, "the first had not ended"
    control.settle_work_action("first", "done")
    assert await load_held_detail(page, WORK) is None, "it ended after the pass began"
    back.state.work_held_pass = replace(held, began=datetime.now(UTC) + timedelta(seconds=1))
    assert await load_held_detail(page, WORK) is not None


@pytest.mark.asyncio
async def test_a3_a_pass_is_enough_for_a_redraw_it_alone_caused(pair):
    back, page, gathered = pair
    builds = routes_works.work_page_builds(page)
    templates = page.state.templates
    works = page.state.work_overview

    async def arrives():
        await back.state.work_overview.refresh()
        works.overview = back.state.work_overview.overview
        gathered.clear()

    await arrives()
    first = await builds.current(page, WORK, templates)
    assert gathered == [back], "nothing older than the question"

    titles = []

    def card_moves():
        titles.append(None)
        overview = works.overview
        works.overview = replace(
            overview,
            cards=tuple(replace(card, title=f"Moved {len(titles)}") for card in overview.cards),
        )

    card_moves()  # but the last pass began before the page's own reading
    gathered.clear()
    second = await builds.current(page, WORK, templates)
    assert second is not first and gathered == [back]

    await arrives()
    card_moves()
    third = await builds.current(page, WORK, templates)
    assert third is not second and gathered == []
    assert third.detail.read_s == back.state.work_held_pass.began_s

    await arrives()
    card_moves()
    page.state.app_state.bus.publish(routes_works.WORK_INPUTS_TOPIC)  # somebody pressed something
    await builds.current(page, WORK, templates)
    assert gathered == [back]


@pytest.mark.asyncio
async def test_a4_a_redraw_for_a_moved_chat_reads_after_the_move(pair):
    back, page, gathered = pair
    builds = routes_works.work_page_builds(page)
    await back.state.work_overview.refresh()
    page.state.work_overview.overview = back.state.work_overview.overview
    await builds.current(page, WORK, page.state.templates)
    gathered.clear()
    moved = time.monotonic()
    page.state.app_state.sessions_changed((CHAT,))
    build = await builds.current(page, WORK, page.state.templates)
    assert gathered == [back] and build.detail.read_s >= moved


@pytest.mark.asyncio
async def test_a_press_during_a_redraw_is_in_what_is_drawn(pair, monkeypatch):
    back, page, _ = pair
    whole = page.state.page_copy.work_part

    async def part(ref, **how):
        found = await whole(ref, **how)
        if len(page.state.page_copy.asked) == 1:
            page.state.control_db.set_work_title(WORK.work_id, "Given meanwhile")
        return found

    monkeypatch.setattr(page.state.page_copy, "work_part", part)
    build = await routes_works.work_page_builds(page).current(page, WORK, page.state.templates)
    assert build.detail.custom_title == "Given meanwhile"
    assert len(page.state.page_copy.asked) == 2


@pytest.mark.asyncio
async def test_a5_a6_a_reading_is_shared_only_by_who_asked_before_it_began(pair, monkeypatch):
    back, page, gathered = pair
    looked, goes_on = [], asyncio.Event()

    async def look():
        looked.append(list(gathered))
        await goes_on.wait()

    back.state.take_in_saved = look
    first = asyncio.create_task(load_work_detail(page, WORK))
    while not looked:
        await asyncio.sleep(0)
    assert gathered == [], "what is saved is taken in before the reading"
    # Saved now: the look already under way may have missed it.
    later = [asyncio.create_task(load_work_detail(page, ref)) for ref in (WORK, WORK)]
    await asyncio.sleep(0.01)
    goes_on.set()
    details = [detail.read_s for detail in await asyncio.gather(first, *later)]
    assert details[0] < details[1] == details[2]
    assert gathered == [back, back] and len(looked) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [NotLive(), RuntimeError("it failed there")])
async def test_a7_without_an_answer_the_page_program_reads_for_itself(pair, error):
    _back, page, gathered = pair
    page.state.page_copy.error = error
    shown = _client(page).get(work_href(WORK.work_id))
    assert shown.status_code == 200 and "The issue" in shown.text
    assert gathered == [page]
    assert len(page.state.page_copy.asked) == 2, "an error may be asked again; a late answer is not"


@pytest.mark.asyncio
async def test_a8_a_work_that_nothing_names_is_not_found(pair):
    _back, page, gathered = pair
    nobody = WorkRef(WORK.repository, 999)
    page.state.issues.refresh_stale_issue_records = None
    assert await load_work_detail(page, nobody, wait_for_issue=False) is None
    assert page not in gathered


@pytest.mark.asyncio
async def test_a10_both_ways_draw_the_same(pair):
    back, page, _ = pair
    asked = await load_work_detail(page, WORK, workspace=True, wait_for_issue=False)
    page.state.page_copy = None
    alone = await load_work_detail(page, WORK, workspace=True, wait_for_issue=False)
    assert (asked.card, asked.chats, asked.custom_title) == (
        alone.card,
        alone.chats,
        alone.custom_title,
    )
    assert asked.message_target == alone.message_target


@pytest.mark.asyncio
async def test_the_dates_a_pass_read_reach_the_page_program(pair, monkeypatch):
    """The page's own key reads them, and the page program makes no pass to read them in."""
    from agentdeck.background import Background
    from agentdeck.page_copy import CopiedWorks

    back, page, _ = pair
    page.state.control_db.set_work_date(WORK.work_id, datetime.now(UTC) + timedelta(days=1), (), "")
    background = Background(back)

    async def ask(what, *args, wait):
        return await background._answer(what, *args)

    page.state.page_copy.ask = ask
    await CopiedWorks(page)._build(now=datetime.now(UTC), changed_since=None)
    assert WORK.work_id in routes_works._dates(page)


@pytest.mark.asyncio
async def test_a_work_listed_for_its_date_alone_is_found(pair):
    _back, page, gathered = pair
    until = datetime.now(UTC) + timedelta(days=1)
    page.state.issues.refresh_stale_issue_records = None
    assert await load_work_detail(page, OTHER, wait_for_issue=False) is None
    page.state.control_db.set_work_date(OTHER.work_id, until, (), "")
    assert await load_work_detail(page, OTHER, wait_for_issue=False) is not None
    assert page not in gathered
