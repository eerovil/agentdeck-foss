"""Show changes on a real Work page with the queue stopped before delivery."""

import io
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_work_ui import WORK, _add, _app

from agentdeck.config import WorkControllerRepository
from agentdeck.db import Db
from agentdeck.models import Capability
from agentdeck.scheduled_messages import ScheduledMessage
from agentdeck.web import routes_presentations, routes_works
from agentdeck.web.work_view import WorkDetail
from agentdeck.work_controller.view import ControllerView, Pull
from agentdeck.work_facts import OutputFact
from agentdeck.work_message import is_agent_message
from agentdeck.work_overview import WorkCard, work_href

POST = "/api" + work_href(WORK.work_id) + "/presentation"
API = "/api/work-presentations/"
TEXT = dict(
    title="Read a screenshot", change="Zoom in", example="Spread two fingers", evidence="Local"
)


def setup_app(tmp_path, monkeypatch):
    app = _app(tmp_path)
    app.state.config.inject.enabled = True
    _add(app, "claude_code:test:worker", WORK, capabilities=frozenset([Capability.INJECT]))
    a, b = (
        OutputFact(
            f"https://github.com/org/shop/pull/{n}",
            "org/shop",
            n,
            "test",
            head=str(n) * 40,
            title=title,
        )
        for n, title in [(1, "Open an image"), (2, "Pinch to zoom")]
    )
    card = WorkCard(
        WORK.work_id,
        work_href(WORK.work_id),
        WORK.source_key,
        "#",
        "Read screenshots without leaving the Work",
        "done",
        (),
        (),
        "",
        None,
        (a,),
        1,
        0,
        None,
        earlier_outputs=(b,),
    )
    details = [WorkDetail(card, None, ())]

    async def detail(*args, **kwargs):
        return details[0]

    monkeypatch.setattr(routes_presentations, "load_work_detail", detail)
    monkeypatch.setattr(routes_works, "load_held_detail", detail)
    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    return app, details


@pytest.fixture
def deck(tmp_path, monkeypatch):
    return setup_app(tmp_path, monkeypatch)


def test_open_save_and_reopen(deck):
    app, details = deck
    db = app.state.db
    client = TestClient(app)
    heads = details[0].presentation_heads
    assert "data-show-changes" in client.get(work_href(WORK.work_id)).text
    assert not db.pending_scheduled_message_ids()

    def press():
        r = client.post(POST, json=heads)
        assert r.status_code == 200, r.text
        return r.json()["items"]

    first, second = press()
    assert press() == [first, second]
    batch = first["batch"]
    assert batch == second["batch"]
    assert db.pending_scheduled_message_ids() == {batch}
    msg = db.load_scheduled_message(batch)
    assert is_agent_message(msg.text) and batch in msg.text
    brief = API + batch + "/brief"
    assert first["section"] in client.get(brief).text
    assert second["section"] in client.get(brief).text
    path = API + second["section"]
    buf = io.BytesIO()
    Image.new("RGB", (10, 20), "red").save(buf, "PNG")
    pic = buf.getvalue()
    form = dict(TEXT, caption="The enlarged question")
    assert client.put(path, data=TEXT).status_code == 422
    assert client.put(path, data=form, files={"image": b"broken"}).status_code == 422
    for _ in range(2):
        assert client.put(path, data=form, files={"image": pic}).status_code == 200
    assert client.put(path, data=dict(TEXT, gap="No screen")).status_code == 409
    assert second["section"] not in client.get(brief).text
    image = client.get(path + "/images/0")
    assert image.headers["x-content-type-options"] == "nosniff"
    assert Image.open(io.BytesIO(image.content)).size == (10, 20)
    assert client.put(
        API + first["section"], data=dict(TEXT, gap="Only a background job")
    ).is_success
    assert client.get(API + batch + "/events").text.count("data: ") == 2
    assert all(r["content"] for r in press())
    assert db.pending_scheduled_message_ids() == {batch}

    card = details[0].card
    details[0] = replace(details[0], card=replace(card, controller=ControllerView(False)))
    assert [r["historical"] for r in press()] == list(heads.values())
    assert db.pending_scheduled_message_ids() == {batch}
    newer = replace(card.outputs[0], head="a" * 40)
    details[0] = replace(details[0], card=replace(card, outputs=(newer, *card.earlier_outputs)))
    changed, old = press()
    assert "gap" in changed and old["content"]
    heads = details[0].presentation_heads
    changed, old = press()
    assert changed["batch"] != batch and old["batch"] == batch
    assert db.pending_scheduled_message_ids() == {batch, changed["batch"]}
    details[0] = replace(details[0], card=replace(card, outputs=(), earlier_outputs=()))
    assert not press()
    assert "data-show-changes" not in client.get(work_href(WORK.work_id)).text


def test_unconfirmed_revisions_or_no_agent_do_not_claim(deck):
    app, details = deck
    client = TestClient(app)
    heads = details[0].presentation_heads
    card = details[0].card
    for controller in [ControllerView(False), ControllerView(True, pulls=(Pull("org/shop#1"),))]:
        details[0] = replace(details[0], card=replace(card, controller=controller))
        assert not any(details[0].presentation_heads.values())
        assert all("gap" in r for r in client.post(POST, json=heads).json()["items"])
    details[0] = replace(details[0], card=card)
    app.state.config.inject.enabled = False
    assert all("gap" in r for r in client.post(POST, json=heads).json()["items"])
    assert not app.state.db.pending_scheduled_message_ids()


def test_the_agent_asks_for_its_own_heads_and_learns_if_a_press_holds_the_merge(deck):
    """#6124: the guide's request, by the issue's plain address and for one pull request."""
    app, details = deck
    (pull, head), *_ = details[0].presentation_heads.items()
    path = f"/api/works/{WORK.repository}/{WORK.number}/presentation"

    def ask():
        answer = TestClient(app).post(path, json={pull: head}).json()
        return answer["merge_press"], [bool(item.get("batch")) for item in answer["items"]]

    assert ask() == (False, [True, False])
    repo = WorkControllerRepository(repository="Org/Shop", merge_press=False)
    cases = (({}, False), ({"merge_press": True}, True), ({"review_only": True}, True))
    for fields, press in cases:
        app.state.config.work_controller.repositories = [repo.model_copy(update=fields)]
        assert ask()[0] is press
    # A part merging into its epic's branch has no press to hold it (#6372).
    app.state.config.work_controller.repositories = [repo.model_copy(update={"merge_press": True})]
    plain = details[0]
    epic = tuple(replace(o, base="epic/5") for o in plain.card.outputs)
    details[0] = replace(plain, card=replace(plain.card, outputs=epic))
    assert ask()[0] is False
    shouted = TestClient(app).post(path, json={pull.upper(): head}).json()
    assert shouted["merge_press"] is False
    details[0] = plain
    # A big stand-in choice holds the merge on a project that has no press.
    app.state.config.work_controller.repositories = [repo]
    db = app.state.control_db
    with db._lock, db._conn as c:
        c.execute(
            "INSERT INTO work_actions(action_id,work_id,action,reserved_at,result)"
            " VALUES('wc-standin:auto:a',?,'wc_standin','2026-12-24','{\"big\":true}')",
            (WORK.work_id,),
        )
    assert ask()[0] is True
    issue = WorkControllerRepository(repository=WORK.repository, standin_hold=False)
    app.state.config.work_controller.repositories = [issue, repo]
    assert ask()[0] is False
    repo.merge_press = True
    assert ask()[0] is True
    repo.merge_press = False
    app.state.config.work_controller.repositories = [repo]
    with db._lock, db._conn as c:
        c.execute("UPDATE work_actions SET outcome='failed'")
    assert ask()[0] is False
    assert len(app.state.db.pending_scheduled_message_ids()) == 1


def test_simultaneous_taps_and_atomic_rollback(tmp_path):
    path = tmp_path / "test.db"
    db = Db(path)
    other = Db(path)
    now = datetime.now(UTC)
    wanted = {"org/shop#1": "a" * 40, "org/shop#2": "b" * 40}

    def reserve(store, key):
        msg = ScheduledMessage(key, "chat", "work", now, now)
        return store.open_presentation("work", wanted.items(), msg, wanted)

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(reserve, db, "first")
        b = pool.submit(reserve, other, "second")
        assert a.result()[0] == b.result()[0]
        assert a.result()[1] != b.result()[1]
    assert len(db.pending_scheduled_message_ids()) == 1
    section = a.result()[0][0][0]
    with pytest.raises(sqlite3.IntegrityError):
        db.save_presentation(section, TEXT, [None])
    assert db.save_presentation(section, dict(TEXT, gap="No screen"), [])
    wanted["org/shop#3"] = "c" * 40
    db.record_scheduled_message(ScheduledMessage("collision", "other", "different", now, now))
    with pytest.raises(sqlite3.IntegrityError):
        reserve(db, "collision")
    assert reserve(other, "retry")[1]


@pytest.mark.browser
async def test_phone_reader(tmp_path, monkeypatch):
    from conftest import async_playwright, wait_until
    from playwright.async_api import expect
    from test_inject import _live_server

    app, _ = setup_app(tmp_path, monkeypatch)
    async with _live_server(app) as base, async_playwright() as driver:
        browser = await driver.chromium.launch()
        page = await browser.new_page(viewport={"width": 375, "height": 700})
        await page.goto(base + work_href(WORK.work_id))
        button = page.locator("[data-show-changes]")
        assert not app.state.db.pending_scheduled_message_ids()
        async with page.expect_response(lambda r: r.url.endswith("/presentation")) as opened:
            await button.click()
        first, second = (await (await opened.value).json())["items"]
        dialog = page.locator(".work-presentation")
        await expect(dialog.locator("article")).to_have_count(2)
        for index in range(2):
            await expect(dialog.locator("article > a").nth(index)).to_have_attribute(
                "href", f"https://github.com/org/shop/pull/{index + 1}/files"
            )
        buf = io.BytesIO()
        Image.new("RGB", (390, 800), "teal").save(buf, "PNG")
        result = await page.request.put(
            base + API + second["section"],
            multipart={
                **TEXT,
                "caption": "Look here",
                "image": {"name": "shot.png", "mimeType": "image/png", "buffer": buf.getvalue()},
            },
        )
        assert result.ok
        await expect(dialog.locator("img")).to_be_visible()
        await dialog.locator("nav button").nth(1).click()
        await dialog.locator("summary").click()
        result = await page.request.put(
            base + API + first["section"], form={**TEXT, "title": "First PR", "gap": "No screen"}
        )
        assert result.ok
        await expect(dialog.get_by_text("2 of 2 saved")).to_be_visible()
        await expect(dialog.locator("details[open]")).to_have_count(1)
        await dialog.locator("img").click()
        await expect(page.locator(".shots-dialog")).to_be_visible()
        await page.keyboard.press("Escape")
        await expect(page.locator(".shots-dialog")).not_to_be_visible()
        await expect(dialog).to_be_visible()
        await dialog.get_by_text("↑ Overview").click()
        await wait_until(
            page, "overview", "()=>document.querySelector('.work-presentation').scrollTop===0"
        )
        await dialog.get_by_text("‹ Work").click()
        await button.click()
        await expect(dialog.get_by_text("2 of 2 saved")).to_be_visible()
        assert app.state.db.pending_scheduled_message_ids() == {first["batch"]}
        await browser.close()
