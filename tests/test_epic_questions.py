"""An epic's chat asks its parts' questions, and a press on one outlives what changes meanwhile
(#4865, #5092). The start form's own test for an account that is restarting is here too, on the
same small deck."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agentdeck.models import Capability, InjectResult, IssueRef, Session, SessionStatus
from agentdeck.poller_ops import BoardScope, BoardView
from agentdeck.work import WorkRef

WORK = WorkRef("eerovil/agentdeck", 2388)
NOW = datetime.now(UTC)
ACCOUNT = "claude_code:test"
WORKER = f"{ACCOUNT}:worker"


def _app(tmp_path, monkeypatch, *, cwd=None):
    from test_web import _app_with_state

    from agentdeck.providers import PROVIDERS

    app = _app_with_state(tmp_path)
    board = BoardView(scopes=(BoardScope("agentdeck", org="eerovil"),))
    app.state.issues.read_board = lambda: board
    app.state.issues.cached_issues = lambda refs: {}
    app.state.config.inject.enabled = True
    state = app.state.app_state
    state.update_session(
        Session(
            key=f"{ACCOUNT}:worker",
            account_key=ACCOUNT,
            session_id="worker",
            status=SessionStatus.IDLE,
            last_activity=NOW,
            title="Worker chat",
            cwd=cwd,
            capabilities=frozenset({Capability.INJECT}),
        )
    )
    state.set_issues(f"{ACCOUNT}:worker", (IssueRef(WORK.repository, WORK.number),))
    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: True)
    return app


def _scanned(app, session_id: str, cwd=None) -> str:
    key = f"{ACCOUNT}:{session_id}"
    app.state.app_state.update_session(
        Session(
            key=key,
            account_key=ACCOUNT,
            session_id=session_id,
            status=SessionStatus.IDLE,
            last_activity=NOW,
            title="Side chat",
            cwd=cwd,
            capabilities=frozenset({Capability.INJECT}),
        )
    )
    return key


def test_the_new_chat_form_keeps_an_account_whose_runtime_is_restarting(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from agentdeck.providers import PROVIDERS

    app = _app(tmp_path, monkeypatch)
    provider = PROVIDERS["claude_code"]
    worker = SimpleNamespace(unreachable=True, available=False)
    monkeypatch.setitem(provider._workers, ACCOUNT, worker)
    monkeypatch.setattr(provider, "can_start_session", lambda account: False)
    client = TestClient(app)

    form = client.get("/chats").text.split('class="new-chat"', 1)[1].split("</details>", 1)[0]
    assert f'value="{ACCOUNT}"' in form

    response = client.post(
        "/sessions/new",
        data={"account_key": ACCOUNT, "cwd": str(tmp_path), "message": "hello"},
        headers={"origin": "http://testserver"},
    )
    assert response.status_code == 422
    assert "try again in a minute" in response.text



def _parts(app, *numbers, epic="OPEN", fresh=True, read=True):
    """The epic's held parts, fresh or not, or none read; and its own cached record in state
    ``epic`` (None: unread)."""
    parts = tuple(
        {"repository": WORK.repository, "number": number, "title": f"P{number}", "state": "open"}
        for number in numbers
    )
    app.state.issues.held_sub_issues = lambda repository, number: (
        ((parts, fresh) if read else (None, False))
        if (repository, number) == (WORK.repository, WORK.number)
        else ((), True)
    )
    epic_ref = (WORK.repository, WORK.number)
    app.state.issues.cached_issues = lambda refs: {
        ref: {"state": epic} for ref in refs if ref == epic_ref and epic is not None
    }


@pytest.mark.browser
@pytest.mark.asyncio
async def test_epic_reconnect_and_delayed_child_answer(tmp_path, monkeypatch):
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.models import InteractionQuestion, PendingInteraction
    from agentdeck.providers import PROVIDERS

    app = _app(tmp_path, monkeypatch, cwd=tmp_path)
    state = app.state.app_state
    _parts(app, 20, 21)
    read = app.state.issues.cached_issues
    parent = f"https://api.github.com/repos/{WORK.repository}/issues/{WORK.number}"
    app.state.issues.cached_issues = lambda refs: {
        **read(refs),
        **{r: {"state": "OPEN", "parent": parent} for r in refs if r[1] in (20, 21)},
    }
    legs = []
    boxes = {}
    for number in (20, 21):
        leg = _scanned(app, str(number), cwd=tmp_path)
        legs.append(leg)
        state.update_session(
            replace(state.sessions[leg], capabilities=frozenset({Capability.INTERACT}))
        )
        state.set_issues(leg, (IssueRef(WORK.repository, number),))
        question = InteractionQuestion("q1", "Timing", f"When should step {number} start?", ())
        boxes[leg] = PendingInteraction(
            "ask", "question", "step", None, "Schedule", questions=(question,)
        )
    child, sibling = legs
    provider = PROVIDERS["claude_code"]
    monkeypatch.setattr(provider, "pending_interaction", lambda a, s: boxes.get(s.key))
    monkeypatch.setattr(provider, "runtime_unreachable", lambda *_: False)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return InjectResult(False, "lost reply", write_uncertain=True)

    monkeypatch.setattr(provider, "answer_interaction", delayed)
    async with _live_server(app) as base, async_playwright() as pw:
        browser = await pw.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        page.set_default_timeout(5000)
        await page.goto(base + state.chat_path_for_session(WORKER), wait_until="domcontentloaded")
        await page.locator(".step-questions-toggle").click()
        first = page.locator(f'[data-step-box="{child}"]')
        field = first.locator("input[type=text]")
        await field.fill("tomorrow")
        await field.evaluate("el => el.setSelectionRange(2, 6)")
        # No change notification. Only the reconnect can discover this update.
        boxes[sibling] = replace(boxes[sibling], title="Changed offline")
        await page.evaluate("htmx.reconnectSSE(document.body, true)")
        await page.get_by_text("Changed offline").wait_for(state="attached")
        assert await field.input_value() == "tomorrow"
        assert await field.evaluate(
            "el => el === document.activeElement && el.selectionStart == 2 && el.selectionEnd == 6"
        )
        send = first.get_by_text("Submit answer")
        await send.click()
        await asyncio.wait_for(started.wait(), 5)
        try:
            boxes[sibling] = replace(boxes[sibling], title="Changed during send")
            state.sessions_changed((sibling,))
            await page.get_by_text("Changed during send").wait_for(state="attached")
            assert await send.is_disabled()
        finally:
            release.set()
        warning = first.get_by_text("Delivery unknown", exact=False)
        await warning.wait_for()
        del boxes[sibling]
        state.sessions_changed((sibling,))
        await page.get_by_text("Changed during send").wait_for(state="detached")
        assert await warning.is_visible() and await send.is_disabled()

        # A new asking under the same ID must not inherit the warning or draft.
        def change(prompt):
            q = replace(boxes[child].questions[0], prompt=prompt)
            boxes[child] = replace(boxes[child], questions=(q,))

        change("Which day?")
        state.sessions_changed((child,))
        await first.get_by_text("Which day?").wait_for()
        assert await send.is_enabled() and not await warning.count()
        assert await field.input_value() == ""
        await field.fill("Monday")
        change("Which month?")
        await send.click()  # stale POST, no SSE notification
        await first.get_by_text("Which month?").wait_for()
        assert await field.input_value() == ""
        del boxes[child]
        await page.evaluate("htmx.reconnectSSE(document.body, true)")
        await first.wait_for(state="detached")
        await browser.close()
