"""A chat shows the GitHub comments its agent posted, as notes the agent never sees (#3227).

Deliveries go through `WebhookLog` and `WebhookTailer`, the same appender and reader the
live path uses, so the consumer is asserted over real stream bytes.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from agentdeck import chat_notes, work_questions
from agentdeck.chat_notes import BACKFILL_MARKER, CONSUMER, ChatNotesService
from agentdeck.db import Db
from agentdeck.github_webhook_log import Repository, WebhookLog
from agentdeck.models import InteractionOption, InteractionQuestion, PendingInteraction
from agentdeck.web import render
from agentdeck.web.routes_chat_notes import router
from agentdeck.webhook_tailer import WebhookTailer

AGENTDECK = Repository(owner="eerovil", name="agentdeck")
BOT = "agentdeck-eerovil[bot]"
SHA = "492522ba7ff9b86d904a86f4e63aed1f8d6c79e6"
IMAGE = f"https://github.com/eerovil/agent-evidence/blob/{SHA}/agentdeck/issue-3/shot.png?raw=1"

counter = iter(range(1_000_000))


def comment_body(
    comment_id: int,
    *,
    number: int = 3,
    action: str = "created",
    login: str = BOT,
    body: str = "Done.",
    created: str = "2026-10-17T05:00:00Z",
    updated: str | None = None,
    pull_request: bool = False,
) -> bytes:
    issue: dict = {"number": number}
    if pull_request:
        issue["pull_request"] = {"url": "https://api.github.com/x"}
    return json.dumps(
        {
            "action": action,
            "issue": issue,
            "comment": {
                "id": comment_id,
                "user": {"login": login},
                "body": body,
                "created_at": created,
                "updated_at": updated or created,
                "html_url": f"https://github.com/{AGENTDECK.slug}/issues/{number}"
                f"#issuecomment-{comment_id}",
            },
            "repository": {"full_name": AGENTDECK.slug},
        }
    ).encode()


def deliver(root: Path, body: bytes, received_at: str | None = None) -> None:
    WebhookLog(root).append(
        body=body,
        headers={"X-GitHub-Delivery": f"d-{next(counter)}", "X-GitHub-Event": "issue_comment"},
        received_at=received_at,
    )


@pytest.fixture
def root(tmp_path):
    return tmp_path / "github-webhooks"


@pytest.fixture
def store(tmp_path):
    db = Db(tmp_path / "deck.db", 30)
    yield db
    db.close()


@pytest.fixture
def reads():
    return []


@pytest.fixture
def service(root, store, reads):
    async def read_html(repository, comment_id):
        reads.append((repository, comment_id))
        return f'<p>Rendered {comment_id}</p><img src="{IMAGE}" alt="shot">'

    return ChatNotesService(
        root,
        store=store,
        # Issue 3 and pull request 4 belong to the chat; nothing else does.
        owner_of_issue=lambda repo, n: ("chat-1", f"{repo}#{n}") if n == 3 else None,
        owner_of_pull=lambda repo, n: ("chat-1", f"{repo}#3") if n == 4 else None,
        own_logins=lambda: frozenset({BOT}),
        read_html=read_html,
    )


def apply_stream(root: Path, service: ChatNotesService) -> None:
    tailer = WebhookTailer(root, consumer="test-apply")
    asyncio.run(service.apply(tailer.read()))
    tailer.commit()


def test_own_comments_on_the_chats_items_become_its_notes(root, store, service, reads):
    deliver(root, comment_body(501, body="Two questions"))
    deliver(root, comment_body(502, number=4, pull_request=True, created="2026-10-17T06:00:00Z"))
    deliver(root, comment_body(503, login="eerovil"))  # a person's comment
    deliver(root, comment_body(504, number=9))  # an item no chat owns
    # GitHub stamped this one an hour late (#3966): it shows when it arrived.
    deliver(
        root,
        comment_body(505, created="2026-10-17T07:57:58Z"),
        received_at="2026-10-17T06:58:00.852894+00:00",
    )
    apply_stream(root, service)

    notes = store.chat_notes("chat-1")
    assert [(n.comment_id, n.number, n.is_pull) for n in notes] == [
        (501, 3, False),
        (502, 4, True),
        (505, 3, False),
    ]
    assert [n.created_at for n in notes] == [
        "2026-10-17T05:00:00Z",
        "2026-10-17T06:00:00Z",
        "2026-10-17T06:58:00Z",
    ]
    assert notes[0].body == "Two questions"
    assert reads == [("eerovil/agentdeck", n) for n in (501, 502, 505)]
    # A later edit keeps the corrected time; a record with no arrival keeps GitHub's.
    deliver(
        root,
        comment_body(
            505, action="edited", created="2026-10-17T07:57:58Z", updated="2026-10-17T08:30:00Z"
        ),
        received_at="2026-10-17T08:30:01+00:00",
    )
    apply_stream(root, service)
    assert store.chat_notes("chat-1")[-1].created_at == "2026-10-17T06:58:00Z"
    assert chat_notes._no_later_than_arrival("2026-10-17T07:57:58Z", "") == ("2026-10-17T07:57:58Z")
    assert notes[0].body_html.startswith("<p>Rendered 501</p>")


def test_the_newest_edit_wins_and_a_delete_removes_the_note(root, store, service, reads):
    deliver(root, comment_body(501, body="first"))
    deliver(root, comment_body(501, action="edited", body="fixed", updated="2026-10-17T05:05:00Z"))
    # A late copy of the original arrives after the edit: it changes nothing.
    deliver(root, comment_body(501, body="first"))
    apply_stream(root, service)

    (note,) = store.chat_notes("chat-1")
    assert (note.body, note.updated_at) == ("fixed", "2026-10-17T05:05:00Z")
    assert note.body_html is not None

    deliver(root, comment_body(501, action="deleted"))
    apply_stream(root, service)
    assert store.chat_notes("chat-1") == []


def test_a_first_start_skips_the_comments_already_on_disk(root, store, service):
    deliver(root, comment_body(501))
    assert service.skip_history() is True
    tailer = WebhookTailer(root, consumer=CONSUMER)
    asyncio.run(service.apply(tailer.read()))
    assert store.chat_notes("chat-1") == []
    # Later starts keep their offset.
    assert service.skip_history() is False


def test_the_one_time_backfill_reads_archives_and_the_live_file(root, store, service, reads):
    # An archived generation holds the older comment and its later edit is in the live file.
    deliver(root, comment_body(501, body="first"))
    live = root / "eerovil" / "agentdeck.jsonl"
    with gzip.open(live.with_name("agentdeck.jsonl.1.gz"), "wb") as archive:
        archive.write(live.read_bytes())
    live.write_bytes(b"")
    deliver(root, comment_body(501, action="edited", body="fixed", updated="2026-10-17T05:05:00Z"))
    deliver(root, comment_body(502, created="2026-10-17T06:00:00Z"))
    deliver(root, comment_body(503, login="eerovil"))

    assert asyncio.run(service.backfill()) == 4
    assert [(n.comment_id, n.body) for n in store.chat_notes("chat-1")] == [
        (501, "fixed"),
        (502, "Done."),
    ]
    assert (root.parent / BACKFILL_MARKER).exists()

    # A truncated archive fails the pass, so it is not marked done and the next start retries.
    (root.parent / BACKFILL_MARKER).unlink()
    archive = live.with_name("agentdeck.jsonl.1.gz")
    archive.write_bytes(archive.read_bytes()[:-20])
    with pytest.raises(EOFError):
        asyncio.run(service.backfill())
    assert not (root.parent / BACKFILL_MARKER).exists()


def test_the_one_time_time_repair_moves_notes_stored_before_the_fix(root, store, service, reads):
    # Kept before #3966 with GitHub's hour-late time, and one kept with a right time.
    deliver(root, comment_body(501, created="2026-10-17T07:57:58Z"), "2026-10-17T06:58:00+00:00")
    deliver(root, comment_body(502, created="2026-10-17T06:10:00Z"), "2026-10-17T06:10:02+00:00")
    deliver(
        root,
        comment_body(503, number=9, created="2026-10-17T07:59:00Z"),
        "2026-10-17T06:59:00+00:00",
    )  # no chat owns it
    for comment_id, created in ((501, "2026-10-17T07:57:58Z"), (502, "2026-10-17T06:10:00Z")):
        store.save_chat_note(
            chat_notes.ChatNote(
                "eerovil/agentdeck",
                comment_id,
                "chat-1",
                3,
                False,
                BOT,
                "u",
                "Done.",
                None,
                created,
                created,
            )
        )

    assert service.repair_times() == 1
    notes = store.chat_notes("chat-1")
    assert [(n.comment_id, n.created_at) for n in notes] == [
        (502, "2026-10-17T06:10:00Z"),
        (501, "2026-10-17T06:58:00Z"),
    ]
    assert reads == []
    assert (root.parent / chat_notes.TIME_REPAIR_MARKER).exists()
    assert service.repair_times() == 0


def test_a_halted_or_failed_time_repair_is_not_marked_done(root, store, service):
    for comment_id in (501, 502):
        deliver(
            root,
            comment_body(comment_id, created="2026-10-17T07:57:58Z"),
            "2026-10-17T06:58:00+00:00",
        )
        store.save_chat_note(
            chat_notes.note_from(
                next(
                    d
                    for d in WebhookTailer(root, consumer="peek").read()
                    if f'"id": {comment_id},' in d.raw_body.decode()
                ),
                frozenset({BOT}),
            )[1]._replace(chat_id="chat-1", created_at="2026-10-17T07:57:58Z")
        )
    marker = root.parent / chat_notes.TIME_REPAIR_MARKER
    # The first write holds the repair thread mid-pass while the deck shuts down.
    entered, release = threading.Event(), threading.Event()
    move = store.move_chat_note_earlier

    def held_move(note):
        entered.set()
        release.wait(5)
        return move(note)

    store.move_chat_note_earlier = held_move

    async def shut_down_mid_pass():
        repair = asyncio.create_task(asyncio.to_thread(service.repair_times))
        await asyncio.to_thread(entered.wait, 5)
        stopping = asyncio.create_task(service.stop())
        await asyncio.sleep(0.05)
        assert not stopping.done()  # stop() waits for the thread
        release.set()
        await stopping
        return await repair

    assert asyncio.run(shut_down_mid_pass()) == 1
    assert not marker.exists()

    # The next start runs it again and finishes it.
    store.move_chat_note_earlier = move
    service._halt.clear()  # as start() does
    assert service.repair_times() == 1
    assert [n.created_at for n in store.chat_notes("chat-1")] == ["2026-10-17T06:58:00Z"] * 2
    marker.unlink()

    # A write that fails (the database already closed) aborts the pass unmarked.
    store.close()
    with pytest.raises(sqlite3.Error):
        service.repair_times()
    assert not marker.exists()


def test_the_card_shows_githubs_rendering_with_images_through_the_deck(root, store, service):
    deliver(root, comment_body(501))
    apply_stream(root, service)
    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)

    html = render.render_chat_notes(templates, store, "chat-1")

    assert 'data-note-id="501"' in html
    assert "agentdeck#3" in html and "not in context" in html
    assert f'src="/github-image/eerovil/agent-evidence/{SHA}/agentdeck/issue-3/shot.png"' in html
    assert "<p>Rendered 501</p>" in html
    # Before GitHub's rendering lands, the plain text shows, escaped.
    store.save_chat_note(
        store.chat_notes("chat-1")[0]._replace(
            comment_id=600, body="<b>raw</b>", updated_at="2026-10-17T07:00:00Z"
        )
    )
    assert "&lt;b&gt;raw&lt;/b&gt;" in render.render_chat_notes(templates, store, "chat-1")
    assert render.render_chat_notes(templates, store, "chat-2") == ""


def test_the_chat_folds_a_long_comment_and_leaves_out_question_copies(root, store, service):
    box = PendingInteraction(
        "b1",
        "question",
        "sid",
        None,
        "Pick",
        questions=(InteractionQuestion("q", "Go", "Build it?", (InteractionOption("Yes"),)),),
    )
    asked = work_questions.render(box)
    bodies = {
        501: "x" * 600,
        502: "## **The plan** <now>\n" + "x" * 600,
        503: asked,
        504: work_questions.closed(asked, "b1"),
        505: "**Closed**\n" + asked.partition("\n")[2],  # as closed before #7048
    }
    for number, body in bodies.items():
        deliver(root, comment_body(number, body=body))
    apply_stream(root, service)
    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)

    html = render.render_chat_notes(templates, store, "chat-1")

    short, long = html.split("<details")[1:]
    assert 'data-note-id="501"' in short and " open>" in short.partition("<summary>")[0]
    assert 'data-note-id="502"' in long and " open>" not in long.partition("<summary>")[0]
    assert "· The plan &lt;now&gt;</span>" in long and "<p>Rendered 502</p>" in long


def test_the_image_route_serves_only_an_image_a_note_shows(
    root, store, service, tmp_path, monkeypatch
):
    deliver(root, comment_body(501))
    apply_stream(root, service)
    calls = []

    async def fake_run(argv, *, timeout, repo=None, owner=None):
        calls.append(argv)
        return 0, json.dumps({"encoding": "base64", "content": "iVBORy1ieXRlcw=="}).encode()

    monkeypatch.setattr(chat_notes.gh_cli, "run", fake_run)
    mentions, on_loop = store.chat_note_html_mentions, []

    def lookup(link):
        # The note lookup reads the database off the event loop (#4881).
        on_loop.append(_on_a_loop())
        return mentions(link)

    monkeypatch.setattr(store, "chat_note_html_mentions", lookup)
    app = FastAPI()
    app.include_router(router)
    app.state.control_db = store
    app.state.github_image_cache = tmp_path / "images"
    client = TestClient(app)
    path = f"/github-image/eerovil/agent-evidence/{SHA}/agentdeck/issue-3/shot.png"

    first = client.get(path)
    assert (first.status_code, first.content) == (200, b"\x89PNG-bytes")
    assert first.headers["content-type"] == "image/png"
    assert client.get(path).content == b"\x89PNG-bytes"
    assert len(calls) == 1  # the second answer came from disk
    assert (
        calls[0][-1]
        == f"repos/eerovil/agent-evidence/contents/agentdeck/issue-3/shot.png?ref={SHA}"
    )
    # A file no note shows, and a type the route never serves, are not there.
    assert client.get(path.replace("shot.png", "secret.png")).status_code == 404
    assert client.get(path.replace("shot.png", "shot.svg")).status_code == 404
    assert on_loop and not any(on_loop)


def _on_a_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_no_test_reaches_the_live_webhook_streams():
    """#3966: a test deck's default streams folder, and the files beside it, are scratch,
    in a child process too."""
    import subprocess
    import sys

    from agentdeck.config import AppConfig

    live = Path("~/.local/share/agentdeck").expanduser()
    assert not AppConfig().github_webhook.path.is_relative_to(live)
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "from agentdeck.config import AppConfig; print(AppConfig().github_webhook.path)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert child.stdout.strip() == str(AppConfig().github_webhook.path)


def test_the_work_page_shows_the_newest_screenshots_comment_through_the_deck(store):
    """#4992: the owner sees the Work's screenshots on its page without asking: the pinned
    images of the agent's newest issue comment showing any, through the image route."""
    from types import SimpleNamespace

    from agentdeck.db import ChatNote
    from agentdeck.web.work_view import WorkDetail, WorkRef, work_screenshots

    other = IMAGE.replace("shot.png", "second.png")
    branch = IMAGE.replace(SHA, "main")

    def note(comment_id, html, *, number=3, is_pull=False):
        store.save_chat_note(
            ChatNote(
                AGENTDECK.slug,
                comment_id,
                "chat-1",
                number,
                is_pull,
                BOT,
                f"https://github.com/{AGENTDECK.slug}/issues/{number}#issuecomment-{comment_id}",
                "body",
                None,
                "2026-10-17T05:00:00Z",
                "2026-10-17T05:00:00Z",
            )
        )
        store.set_chat_note_html(AGENTDECK.slug, comment_id, "2026-10-17T05:00:00Z", html)

    app = SimpleNamespace(state=SimpleNamespace(control_db=store))
    ref = WorkRef("eerovil/agentdeck", 3)
    assert work_screenshots(app, ref) is None
    note(10, f'<img src="{IMAGE}" alt="Old &amp; first">')
    note(
        11,
        f'<img src="{IMAGE}" alt="A &amp; B"><img src="{other}" alt="">'
        f'<img src="{IMAGE}"><img src="{branch}" alt="unpinned">',
    )
    # A newer comment with no pinned image, one on a pull request, another issue's: not it.
    note(12, f'<img src="{branch}">')
    note(13, f'<img src="{other}">', is_pull=True)
    note(14, f'<img src="{other}">', number=4)
    note(15, "<p>no images</p>")
    # Later comments linking code at a commit do not push the screenshots out (#4993 helpers).
    for comment_id in range(16, 46):
        note(comment_id, f'<a href="https://github.com/o/r/blob/{SHA}/src/x.py">x.py</a>')

    shots = work_screenshots(app, ref)
    route = f"/github-image/eerovil/agent-evidence/{SHA}/agentdeck/issue-3"
    assert shots.url.endswith("#issuecomment-11")
    assert shots.images == ((f"{route}/shot.png", "A & B"), (f"{route}/second.png", ""))
    # The image route serves what the strip shows: the note's rendering mentions the link.
    assert store.chat_note_html_mentions(
        chat_notes.blob_link("eerovil", "agent-evidence", SHA, "agentdeck/issue-3/second.png")
    )

    # The page key follows the strip: deleting its comment moves it to the one before.
    from agentdeck.web.routes_works import _own_records

    key = _own_records(app, ref)
    store.delete_chat_note(AGENTDECK.slug, 11)
    assert work_screenshots(app, ref).url.endswith("#issuecomment-10")
    assert _own_records(app, ref) != key

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    card = SimpleNamespace(derived=False, work_id="github_issue:eerovil/agentdeck#3")
    section = templates.get_template("partials/work_detail.html")

    def render_section(detail):
        return section.render(section="screenshots", detail=detail, status=None)

    html = render_section(WorkDetail(card, None, (), (), screenshots=shots))
    assert html.count("data-work-shot") == 2
    assert f'src="{route}/shot.png" alt="A &amp; B"' in html
    assert 'href="https://github.com/eerovil/agentdeck/issues/3#issuecomment-11"' in html
    assert render_section(WorkDetail(card, None, (), ())).strip() == ""
    # The section is live: a new strip moves its inputs, so its markup is sent again.
    from agentdeck.web.work_view import SECTION_INPUTS, WORK_SECTIONS

    assert "screenshots" in WORK_SECTIONS
    assert SECTION_INPUTS["screenshots"](WorkDetail(card, None, (), ()), None) != SECTION_INPUTS[
        "screenshots"
    ](WorkDetail(card, None, (), (), screenshots=shots), None)


@pytest.mark.browser
async def test_a_tap_on_a_screenshot_opens_them_large_one_at_a_time(tmp_path):
    """#6017: the strip's pictures open in a full-window view at the one tapped; a swipe, the
    buttons and the arrow keys move on, and a live update of the page leaves the view alone."""
    from types import SimpleNamespace

    from conftest import async_playwright, wait_until
    from test_inject import _live_server, _web_app

    from agentdeck.web.work_view import WorkDetail, WorkScreenshots

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    card = SimpleNamespace(derived=False, work_id="github_issue:eerovil/agentdeck#3")

    def strip(*names):
        shots = WorkScreenshots("https://github.com/x", tuple((f"/shot/{n}", n) for n in names))
        detail = WorkDetail(card, None, (), (), screenshots=shots)
        template = templates.get_template("partials/work_detail.html")
        return template.render(section="screenshots", detail=detail, status=None)

    async def picture(route):
        if "broken" in route.request.url:
            return await route.fulfill(status=502)
        width = 1200 if "wide" in route.request.url else 200
        await route.fulfill(
            content_type="image/svg+xml",
            body=f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="300">'
            '<rect width="100%" height="100%" fill="teal"/></svg>',
        )

    put = """html => { let el = document.getElementById('strip-here');
      if (!el) {
        el = document.createElement('div'); el.id = 'strip-here'; document.body.prepend(el); }
      el.innerHTML = html; }"""
    state = """() => { const d = document.querySelector('.shots-dialog');
      return d && d.open ? [d.querySelector('.shots-count').textContent,
        d.querySelector('.shots-caption').textContent,
        d.querySelector('.shots-previous').disabled,
        d.querySelector('.shots-next').disabled] : null; }"""

    async with _live_server(_web_app(tmp_path)) as base_url, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 780})
        await page.route("**/shot/*", picture)
        await page.goto(f"{base_url}/")
        await wait_until(page, "work_shots.js ran", "() => !!window.agentdeckWorkShots")
        await page.evaluate(put, strip("one", "wide", "broken", "four"))

        async def shows(*expected):
            await wait_until(
                page,
                f"the view shows {expected}",
                f"() => JSON.stringify(({state})()) === "
                + repr(json.dumps(expected, separators=(",", ":"))),
            )

        await page.click("[data-work-shot] >> nth=1")
        await shows("2 / 4", "wide", False, False)
        box = await page.locator(".shots-dialog").bounding_box()
        assert (box["width"], box["height"]) == (390, 780)

        # Drawn smaller than it is: a tap shows it whole size, another shrinks it.
        wide = page.locator(".shots-slide img").nth(1)
        await wait_until(
            page,
            "the picture loaded",
            "() => document.querySelectorAll('.shots-slide img')[1].naturalWidth === 1200",
        )
        assert (await wide.bounding_box())["width"] <= 390
        await wide.click()
        assert (await wide.bounding_box())["width"] == 1200
        await wide.click()
        assert (await wide.bounding_box())["width"] <= 390

        # Two fingers zoom it about the point between them; back together, it fits again.
        session = await page.context.new_cdp_session(page)

        async def fingers(kind, *xs):
            points = [{"x": x, "y": 380, "id": i} for i, x in enumerate(xs)]
            await session.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})

        fitted = await wide.bounding_box()
        # The first finger lands on the ‹ button.
        await fingers("touchStart", 30)
        await fingers("touchStart", 30, 130)
        await fingers("touchMove", 5, 205)
        zoomed = await wide.bounding_box()
        assert abs(zoomed["width"] - 2 * fitted["width"]) < 2
        assert (
            abs((105 - zoomed["x"]) / zoomed["width"] - (80 - fitted["x"]) / fitted["width"]) < 0.01
        )
        await fingers("touchMove", 30, 130)
        assert await wide.bounding_box() == fitted
        await fingers("touchEnd")

        # A live update replaces the strip under the open view.
        await page.evaluate(put, strip("new"))
        await shows("2 / 4", "wide", False, False)
        # One that cannot be loaded still says what it is, and does not stop the row.
        await page.click(".shots-next")
        await shows("3 / 4", "broken", False, False)
        await page.keyboard.press("ArrowRight")
        await shows("4 / 4", "four", False, True)
        await page.keyboard.press("ArrowRight")
        await shows("4 / 4", "four", False, True)
        await page.keyboard.press("ArrowLeft")
        await shows("3 / 4", "broken", False, False)
        # The phone's own sideways scroll, which a swipe is.
        await page.evaluate("document.querySelector('.shots-track').scrollLeft = 0")
        await shows("1 / 4", "one", True, False)
        await page.keyboard.press("Escape")
        await wait_until(page, "the view closed", f"() => ({state})() === null")

        # One picture alone: nothing to step to. A tap beside it closes.
        await page.click("[data-work-shot]")
        await shows("", "new", True, True)
        assert not await page.locator(".shots-next").is_visible()
        await page.locator(".shots-slide").click(position={"x": 10, "y": 10})
        await wait_until(page, "a tap beside closes", f"() => ({state})() === null")

        # A click meant for a new tab still opens one.
        async with page.context.expect_page():
            await page.click("[data-work-shot]", modifiers=["ControlOrMeta"])
        assert await page.evaluate(state) is None
        await browser.close()
