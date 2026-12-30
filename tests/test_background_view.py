"""The Background list of a chat and of a Work (#6137): what is shown, and what never is."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_transcripts import _background_launch, _write
from test_work_ui import OTHER, WORK, _add, _app, _client

from agentdeck.models import BACKGROUND_TASK_ACTIVITY, SessionStatus
from agentdeck.providers import PROVIDERS
from agentdeck.providers.base import BackgroundCommand
from agentdeck.wake_on import parse_request
from agentdeck.web.background_view import every_words, program_name, safe_words
from agentdeck.web.render import chat_time
from agentdeck.work_overview import work_href

CHAT = "claude_code:test:worker"
CHAT_LIST = f"/partials/sessions/{CHAT}/background"
WORK_LIST = "/partials" + work_href(WORK.work_id) + "/background"


def _jobs(app, *rows, status=200):
    def answer(request):
        return httpx.Response(status, json={"jobs": list(rows)})

    app.state.runtime_http = httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="http://runtime"
    )


def _job(job_id, state, label="", **more):
    now = time.time()
    return {
        "id": job_id,
        "state": state,
        "label": label,
        "command": ["KEY=TOPSECRET", "/x/make", "TOPSECRET"],
        "cwd": "/TOPSECRET",
        "submitted_at": now,
        "started_at": now,
        "session_key": CHAT,
        "finished_at": now if state in ("done", "failed") else None,
        "note": "TOPSECRET",
        **more,
    }


def _wait(app, session_key=CHAT, **body):
    fields = parse_request(**body)
    chat_id = app.state.app_state.chat_identity_key(session_key)
    return app.state.wake_on.register(session_key, chat_id, **fields)


@pytest.fixture
def app(tmp_path):
    app = _app(tmp_path)
    _add(app, CHAT, WORK, title="Worker chat")
    _jobs(app)
    return app


def _check(app, name="the harmless test file", **more):
    return _wait(
        app,
        after_minutes=180,
        waiting_for=name,
        check={"command": "test -e /TOPSECRET", "every_minutes": 30},
        **more,
    )


def test_a_scheduled_check_is_listed_in_its_chat_and_its_work(app):
    client = _client(app)
    status = client.get(f"/sessions/{CHAT}").text
    assert 'id="chat-background"' in status and "bg-open" not in status
    assert "Nothing of this chat is running or scheduled" in client.get(CHAT_LIST).text

    wait = _check(app)
    assert "bg-open" in client.get(f"/sessions/{CHAT}").text
    assert f'hx-get="{WORK_LIST}"' in client.get(work_href(WORK.work_id)).text
    for url in (CHAT_LIST, WORK_LIST):
        html = client.get(url).text
        for words in (
            "the harmless test file",
            "Scheduled",
            "every 30 min",
            "next run",
            "Worker chat",
            WORK.source_key,
            "Recurring check",
            chat_time(datetime.fromtimestamp(wait.check_at, UTC)),
            chat_time(datetime.fromtimestamp(wait.deadline, UTC)),
        ):
            assert words in html, (url, words)
        assert "TOPSECRET" not in html

    app.state.wake_on.registry.start_check(wait.id, wait.check_gen, time.time())
    assert "Running now" in client.get(CHAT_LIST).text
    assert client.delete(f"/api/sessions/{CHAT}/wake-on").status_code == 200
    for url in (CHAT_LIST, WORK_LIST):
        html = client.get(url).text
        assert "Cancelled" in html and "Ended lately" in html and "Scheduled" not in html
    assert "bg-open" not in client.get(f"/sessions/{CHAT}").text
    assert client.get("/partials/works/not-a-work/background").status_code == 404


def test_jobs_and_shell_commands_are_named_without_their_command(app, monkeypatch):
    _jobs(
        app,
        _job("1", "running", "Focused tests"),
        _job("2", "queued"),
        _job("3", "failed", "Nightly export token=TOPSECRET"),
        _job("4", "unresolved", "Lost one"),
        _job("5", "running", "Somebody else's", session_key="claude_code:test:else"),
    )
    _add(
        app,
        CHAT,
        WORK,
        title="Worker chat",
        status=SessionStatus.LIVE,
        thinking=True,
        activity=BACKGROUND_TASK_ACTIVITY,
    )
    commands = (
        BackgroundCommand("Build the docs", "TOPSECRET"),
        BackgroundCommand("", "A=TOPSECRET rsync TOPSECRET"),
    )
    monkeypatch.setattr(
        PROVIDERS["claude_code"], "background_commands", lambda account, session: commands
    )
    client = _client(app)
    assert "bg-open" in client.get(f"/sessions/{CHAT}").text
    for url in (CHAT_LIST, WORK_LIST):
        html = client.get(url).text
        for words in (
            "Focused tests",
            "Running now",
            "A make command",
            "Queued",
            "Failed",
            "Nightly export [redacted]",
            "Result unknown",
            "Build the docs",
            "A rsync command",
        ):
            assert words in html, (url, words)
        assert "TOPSECRET" not in html and "Somebody else" not in html


def test_a_claude_chats_commands_are_read_only_while_its_process_lives(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    _write(path, [_background_launch("b1")])
    provider = PROVIDERS["claude_code"]
    monkeypatch.setattr(provider, "_transcript_path", lambda account, session: path)
    live = SimpleNamespace(status=SessionStatus.LIVE)
    assert len(provider.background_commands(None, live)) == 1
    gone = SimpleNamespace(status=SessionStatus.IDLE)
    assert provider.background_commands(None, gone) == ()


def test_a_source_that_cannot_be_read_is_named_and_hides_nothing_else(app):
    _check(app)
    _jobs(app, status=503)
    html = _client(app).get(CHAT_LIST).text
    assert "Could not read its queued commands" in html and "the harmless test file" in html
    app.state.wake_on.registry.path.write_text("{broken")
    html = _client(app).get(CHAT_LIST).text
    assert "Could not read its scheduled checks" in html and "Nothing of" not in html


def test_a_shared_chats_entry_for_one_work_is_not_on_the_other(app):
    _add(app, CHAT, WORK, OTHER, title="Worker chat")
    _check(app, "only for this Work", work_id=WORK.work_id)
    _check(app, "for either")
    _jobs(app, _job("1", "running", "Its job", work_id=WORK.work_id))
    client = _client(app)
    mine = client.get(WORK_LIST).text
    other = client.get("/partials" + work_href(OTHER.work_id) + "/background").text
    assert "only for this Work" in mine and "Its job" in mine and "for either" in mine
    assert "only for this Work" not in other and "Its job" not in other and "for either" in other


def test_a_chat_newer_than_the_front_pages_last_build_is_listed(app):
    """The front page's map waits while nobody watches; the list never reads that one."""
    old = app.state.app_state.work_projection()
    app.state.work_overview = SimpleNamespace(overview=SimpleNamespace(projection=old))
    late = "claude_code:test:late"
    _add(app, late, WORK, title="Late chat")
    _add(app, "claude_code:test:new", OTHER, title="New Work")
    _wait(app, late, after_minutes=20, waiting_for="the late check")
    _wait(app, "claude_code:test:new", after_minutes=20, waiting_for="the new check")
    client = _client(app)
    assert "the late check" in client.get(WORK_LIST).text
    other = "/partials" + work_href(OTHER.work_id) + "/background"
    assert "the new check" in client.get(other).text


def test_the_page_words_each_end_and_the_runs_so_far(app):
    registry = app.state.wake_on.registry
    client = _client(app)
    for outcome, words in (
        ("finished", "Finished"),
        ("failed", "Failed"),
        ("expired", "Expired"),
        ("came", "Time came"),
    ):
        registry.remove([_check(app, f"check {outcome}").id], outcome=outcome)
        assert words in client.get(CHAT_LIST).text
    wait = _check(app)
    assert "runs so far" not in client.get(CHAT_LIST).text
    registry.settle_check(wait.id, wait.check_gen, time.time(), last="not yet")
    assert "runs so far 1" in client.get(CHAT_LIST).text


def test_words_for_names_and_intervals():
    assert [every_words(s) for s in (300, 1800, 3600, 5400, 21600)] == [
        "every 5 min",
        "every 30 min",
        "every hour",
        "every 90 min",
        "every 6 h",
    ]
    assert program_name(["A=b", "/usr/bin/pytest", "-q"]) == "pytest"
    assert program_name("$(cat x)") == "" and program_name([]) == ""
    for value in ('"correct horse battery"', "$(cat my secret)", "`cat my secret`", "(a b c)"):
        assert program_name(f"PASS={value} cmd") in ("", "cmd"), value
    assert program_name('PASS="correct horse battery" cmd') == "cmd"
    assert program_name("PASS='open quote cmd") == ""
    assert safe_words("Authorization: Bearer abcdef0123456789abcdef", "") == "[redacted]"
    assert safe_words("look at xoxb-123456789012 now", "") == "look at [redacted] now"
    assert len(safe_words("x" * 500, "")) == 120


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_list_opens_from_the_chat_header_and_the_work_page(app):
    from conftest import async_playwright
    from test_web import _live_server

    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(f"{base}/sessions/{CHAT}")
        head = page.locator(".session-detail-head")
        height = (await head.bounding_box())["height"]
        assert not await page.locator(".bg-open").count()

        wait = _check(app)
        _check(app, "the second one")
        app.state.wake_on.registry.start_check(wait.id, wait.check_gen, time.time())
        _jobs(app, _job("1", "failed", "Focused tests"))
        await page.goto(f"{base}/sessions/{CHAT}")
        assert (await head.bounding_box())["height"] == height
        if shots:
            await page.screenshot(path=str(Path(shots) / "6137-header.png"))
        await page.locator(".bg-open").click()
        panel = page.locator("#chat-background")
        await panel.get_by_text("the harmless test file").wait_for()
        if shots:
            await page.screenshot(path=str(Path(shots) / "6137-chat.png"))
        # Read again while open, and again on the next opening.
        app.state.wake_on.registry.remove([wait.id], outcome="cancelled")
        await panel.get_by_role("button", name="Refresh").click()
        await panel.get_by_text("Cancelled").wait_for()
        await page.keyboard.press("Escape")
        await page.locator(".chat-more-open").click()
        await page.locator(".bg-more").click()
        await panel.get_by_text("the second one").wait_for()

        await page.goto(base + work_href(WORK.work_id) + "#work")
        fold = page.locator("#work-background")
        await fold.locator(":scope > summary").click()
        await fold.get_by_text("the second one").wait_for()
        if shots:
            await fold.scroll_into_view_if_needed()
            await page.screenshot(path=str(Path(shots) / "6137-work.png"))
        if shots:
            await page.set_viewport_size({"width": 1280, "height": 800})
            await page.goto(f"{base}/sessions/{CHAT}")
            await page.locator(".bg-open").click()
            await panel.get_by_text("the second one").wait_for()
            await page.screenshot(path=str(Path(shots) / "6137-desktop.png"))
        await browser.close()
