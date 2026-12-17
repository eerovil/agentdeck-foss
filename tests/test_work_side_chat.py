"""A side chat started from a Work's page (#2388).

It runs in the Work's checkout, is linked to the Work once it exists, and is never a Run:
no Run trace row, no ``session_run_bindings`` row, so the Poller never takes it for the
card's worker. The press's action id is also the chat's session token, so a replay never
starts a second chat.
"""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck.models import (
    Capability,
    InjectResult,
    IssueRef,
    PullRequestRef,
    Session,
    SessionStatus,
)
from agentdeck.poller_ops import BoardScope, BoardView
from agentdeck.work import WorkBinding, WorkChatFacts, WorkEvidence, WorkRef, build_work_projection
from agentdeck.work_overview import work_href
from agentdeck.work_side_chat import (
    context_line,
    first_message,
    local_repository_checkout,
    prefilled_account,
    work_checkout,
    work_pull_requests,
)
from agentdeck.work_workspace import (
    CwdObservation,
    PathObservation,
    RepositoryRole,
    WorkPullRequest,
    WorkRepositoryContext,
    WorkspaceProbe,
    WorktreeObservation,
    WorkWorkspace,
)

WORK = WorkRef("eerovil/agentdeck", 2388)
NOW = datetime.now(UTC)
ACCOUNT = "claude_code:test"


def _repo(path, remote: str = "https://github.com/eerovil/agentdeck.git"):
    path.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", "-b", "master"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run([*git, "remote", "add", "origin", remote], check=True)
    return path


# --- the pure pieces -------------------------------------------------------------------------


def test_a_side_chat_binding_is_direct_membership_with_no_run():
    projection = build_work_projection(
        [
            WorkChatFacts(
                chat_id="c:side",
                bindings=(WorkBinding("c:side", WORK.work_id, WorkEvidence.SIDE_CHAT),),
            )
        ]
    )
    work = projection.get(WORK)
    assert work is not None and work.chat_ids == ("c:side",)
    (membership,) = work.memberships
    assert membership.direct
    assert [p.evidence for p in membership.provenance] == [WorkEvidence.SIDE_CHAT]


def test_the_context_line_names_the_work_and_its_pull_requests_only():
    issue = IssueRef("eerovil/agentdeck", 123)
    assert context_line(issue, ()) == "Context: Work for eerovil/agentdeck#123."
    pulls = (PullRequestRef("eerovil/agentdeck", 456), PullRequestRef("eerovil/agentdeck", 457))
    assert (
        context_line(issue, pulls) == "Context: Work for eerovil/agentdeck#123 (PR #456, PR #457)."
    )
    other = (PullRequestRef("EeroVil/agent-evidence", 9),)
    assert context_line(issue, other) == (
        "Context: Work for eerovil/agentdeck#123 (PR EeroVil/agent-evidence#9)."
    )
    assert first_message(issue, (), "  look at it \n") == (
        "Context: Work for eerovil/agentdeck#123.\n\nlook at it"
    )


def _seen(path: str, repository: str = "eerovil/agentdeck", exists: bool = True) -> PathObservation:
    return PathObservation(
        path, exists=exists, toplevel=path if exists else "", repository=repository
    )


def _workspace(*repos: WorkRepositoryContext, primary: str = "") -> WorkWorkspace:
    return WorkWorkspace(work_id=WORK.work_id, repositories=repos, primary=primary)


def test_the_work_checkout_is_a_code_worktree_first_and_never_an_artifact_or_a_gone_path():
    artifacts = WorkRepositoryContext(
        "eerovil/agent-evidence",
        roles=(RepositoryRole.ARTIFACT,),
        worktrees=(WorktreeObservation("/a", True, _seen("/a"), ()),),
    )
    code = WorkRepositoryContext(
        "eerovil/agentdeck",
        roles=(RepositoryRole.SOURCE,),
        worktrees=(
            WorktreeObservation("/gone", True, _seen("/gone", exists=False), ()),
            WorktreeObservation("/wt", True, _seen("/wt"), ()),
        ),
        cwds=(CwdObservation("k", "c", "/chat", _seen("/chat"), None),),
    )
    assert work_checkout(_workspace(artifacts, code), WORK) == "/wt"
    only_cwd = WorkRepositoryContext("eerovil/agentdeck", roles=(), cwds=code.cwds)
    assert work_checkout(_workspace(artifacts, only_cwd), WORK) == "/chat"
    assert work_checkout(_workspace(artifacts), WORK) == ""
    assert work_checkout(None, WORK) == ""


def test_the_workspace_pull_requests_are_listed_once_each():
    pull = WorkPullRequest("eerovil/agentdeck", 5, "https://github.com/eerovil/agentdeck/pull/5")
    again = WorkPullRequest("EeroVil/AgentDeck", 5, "https://github.com/EeroVil/AgentDeck/pull/5")
    repo = WorkRepositoryContext("eerovil/agentdeck", roles=(), pull_requests=(pull, again))
    assert work_pull_requests(_workspace(repo)) == (PullRequestRef("eerovil/agentdeck", 5),)
    assert work_pull_requests(None) == ()


def test_a_local_checkout_is_a_main_checkout_of_the_works_repository(tmp_path):
    other = _repo(tmp_path / "other", "https://github.com/eerovil/trailhead.git")
    ours = _repo(tmp_path / "agentdeck")
    (ours / "src").mkdir()
    candidates = [str(other), "", str(ours / "src"), str(tmp_path / "missing"), str(ours)]
    assert local_repository_checkout(WORK, candidates) == str(ours.resolve())
    assert local_repository_checkout(WORK, [str(other)]) == ""


def test_the_works_own_checkout_is_found_past_the_probes_folder_limit(tmp_path):
    # #4443: the overlays list 40 folders, the wanted one 33rd, and the probe inspects only 24.
    others = [_repo(tmp_path / f"o{n}", f"https://github.com/eerovil/o{n}.git") for n in range(3)]
    # A longer name that starts with the Work's is not its repository, so it is not tried first.
    others.append(_repo(tmp_path / "fork", "https://github.com/eerovil/agentdeck-fork.git"))
    ours = _repo(tmp_path / "agentdeck", "git@github.com:EeroVil/AgentDeck.git")
    candidates = [str(others[-1]), *map(str, others[:-1]), str(ours)]
    assert local_repository_checkout(WORK, candidates, WorkspaceProbe(limit=1)) == str(
        ours.resolve()
    )


class _Chat:
    def __init__(self, key: str, minutes_ago: int | None):
        self.session_key = key
        self.last_activity = NOW - timedelta(minutes=minutes_ago) if minutes_ago else None


class _Leg:
    def __init__(self, account_key: str):
        self.account_key = account_key


def test_the_account_is_the_latest_chats_when_it_can_start_one():
    sessions = {"a:x:1": _Leg("a:x"), "b:y:2": _Leg("b:y")}
    chats = [_Chat("a:x:1", 30), _Chat("b:y:2", 5)]
    assert prefilled_account(chats, sessions, ["a:x", "b:y"]) == "b:y"
    # The latest chat's account cannot start one: the deck's default, not an older chat's.
    assert prefilled_account(chats, sessions, ["c:z", "a:x"]) == "c:z"
    assert prefilled_account([], sessions, ["a:x"]) == "a:x"
    assert prefilled_account(chats, sessions, []) == ""


# --- linking once the chat exists ------------------------------------------------------------


def _app(tmp_path, monkeypatch, *, cwd=None, starts=None):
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
    if starts is not None:
        count = iter(range(1, 1000))

        async def start_session(account, cwd, message, *, timeout_s, session_token=None, **kw):
            starts.append((str(cwd), message, session_token))
            return InjectResult(True, session_id=f"side{next(count)}")

        monkeypatch.setattr(PROVIDERS["claude_code"], "start_session", start_session)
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


def test_a_pending_side_chat_is_linked_once_it_exists_and_then_forgotten(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    state, control = app.state.app_state, app.state.control_db
    pull = "https://github.com/eerovil/agentdeck/pull/2400"
    assert control.record_work_side_chat("press-0001", WORK.work_id, [pull])

    # Not named yet: nothing happens and the row stays.
    assert state.finalize_work_side_chats() == 0
    assert [row.action_id for row in control.pending_work_side_chats()] == ["press-0001"]

    key = _scanned(app, "side1")
    state.bind_session_token("press-0001", key)
    assert state.finalize_work_side_chats() == 1
    assert control.pending_work_side_chats() == []
    assert state.issues_for(key) == (IssueRef("eerovil/agentdeck", 2388),)
    assert state.pull_requests_for(key) == (PullRequestRef("eerovil/agentdeck", 2400),)
    evidence = {(row.session_key, row.evidence) for row in control.session_work_bindings()}
    assert (key, "side_chat") in evidence
    # Never a Run: no binding a Run reader could see.
    assert control.session_run_bindings(session_key=key) == []
    assert control.latest_session_run(key) is None
    work = state.work_projection().get(WORK)
    assert state.chat_identity_key(key) in work.chat_ids
    # Linking again is a no-op.
    assert state.finalize_work_side_chats() == 0


def test_a_crash_before_the_delete_links_again_without_duplicates(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    state, control = app.state.app_state, app.state.control_db
    key = _scanned(app, "side1")
    state.bind_session_token("press-0002", key)
    control.record_work_side_chat("press-0002", WORK.work_id, [])
    monkeypatch.setattr(control, "delete_work_side_chat", lambda action_id: None)
    assert state.finalize_work_side_chats() == 1
    assert state.finalize_work_side_chats() == 1
    assert state.issues_for(key) == (IssueRef("eerovil/agentdeck", 2388),)
    assert [row.evidence for row in control.session_work_bindings() if row.session_key == key] == [
        "side_chat"
    ]


def test_a_start_nothing_ever_named_is_dropped_after_a_day(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    state, control = app.state.app_state, app.state.control_db
    control.record_work_side_chat("press-0003", WORK.work_id, [])
    assert state.finalize_work_side_chats(now=NOW + timedelta(hours=23)) == 0
    assert len(control.pending_work_side_chats()) == 1
    assert state.finalize_work_side_chats(now=NOW + timedelta(hours=25)) == 0
    assert control.pending_work_side_chats() == []


# --- the route -------------------------------------------------------------------------------


async def _settle(app):
    for _ in range(50):
        await asyncio.sleep(0)
    tasks = [task for task in app.state.injector._new_tasks.values() if not task.done()]
    if tasks:
        await asyncio.gather(*tasks)


async def _post(app, data):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(work_href(WORK.work_id) + "/new-chat", data=data)
        await _settle(app)
        return response


def _press(action_id: str, message: str = "Find why the flaky test flakes") -> dict:
    return {"message": message, "account_key": ACCOUNT, "client_action_id": action_id}


@pytest.mark.asyncio
async def test_new_chat_starts_once_in_the_works_checkout_and_joins_the_work(tmp_path, monkeypatch):
    checkout = _repo(tmp_path / "checkout")
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=checkout, starts=starts)
    state = app.state.app_state

    page = await asyncio.to_thread(
        lambda: (
            __import__("fastapi.testclient").testclient.TestClient(app).get(work_href(WORK.work_id))
        )
    )
    assert "data-work-new-chat-open" in page.text
    assert f'data-work-new-chat-folder="{checkout.resolve()}"' in page.text

    # A secret is never a new chat's first message (#4610), and the press stays free.
    secret = await _post(app, _press("side-chat-0001", "/secret TOKEN hunter2"))
    assert secret.status_code == 422 and "hunter2" not in secret.text
    assert starts == []

    first = await _post(app, _press("side-chat-0001"))
    assert first.status_code == 202, first.text
    assert first.headers["X-AgentDeck-New-Chat"] == "started"
    assert 'id="work-new-chat-result"' in first.text
    # A double press, and a retry with different text, are the same press.
    again = await _post(app, _press("side-chat-0001", "something else"))
    assert again.status_code == 202 and again.headers["X-AgentDeck-New-Chat"] == "started"
    assert len(starts) == 1
    cwd, message, token = starts[0]
    assert cwd == str(checkout.resolve())
    assert token == "side-chat-0001"
    assert message == (
        "Context: Work for eerovil/agentdeck#2388.\n\nFind why the flaky test flakes"
    )

    # The next scan names it; the collector links it to the Work, never to a Run.
    key = _scanned(app, "side1", cwd=checkout)
    assert state.session_key_for_token("side-chat-0001") == key
    assert state.finalize_work_side_chats() == 1
    assert state.issues_for(key) == (IssueRef("eerovil/agentdeck", 2388),)
    assert app.state.control_db.session_run_bindings(session_key=key) == []
    html = await asyncio.to_thread(
        lambda: (
            __import__("fastapi.testclient")
            .testclient.TestClient(app)
            .get(work_href(WORK.work_id))
            .text
        )
    )
    chats = html.split('id="work-chats"', 1)[1].split("</details>", 1)[0]
    assert "Side chat" in chats
    inspector = html.split('id="work-inspector"', 1)[1]
    assert "side chat" in inspector
    assert 'id="work-runs"' not in html  # the Runs section went with the Poller's Runs

    # A new deliberate press is a new chat.
    assert (await _post(app, _press("side-chat-0002"))).status_code == 202
    assert len(starts) == 2
    await app.state.injector.stop()


@pytest.mark.asyncio
async def test_with_no_checkout_anywhere_nothing_is_started(tmp_path, monkeypatch):
    starts: list = []
    app = _app(tmp_path, monkeypatch, starts=starts)
    response = await _post(app, _press("side-chat-0003"))
    assert response.status_code == 409
    assert "No checkout of eerovil/agentdeck on this host" in response.text
    assert starts == [] and app.state.control_db.pending_work_side_chats() == []
    # Nothing was reserved, so the same press may go again once a checkout exists.
    assert app.state.control_db.work_action("side-chat-0003") is None


@pytest.mark.asyncio
async def test_a_local_checkout_of_the_repository_is_the_fallback(tmp_path, monkeypatch):
    local = _repo(tmp_path / "agentdeck")
    starts: list = []
    app = _app(tmp_path, monkeypatch, starts=starts)
    app.state.config.inject.new_chat_default_cwd = str(local)
    assert (await _post(app, _press("side-chat-0004"))).status_code == 202
    assert [cwd for cwd, _, _ in starts] == [str(local.resolve())]
    await app.state.injector.stop()


@pytest.mark.asyncio
async def test_an_undeliverable_first_message_is_refused_before_anything(tmp_path, monkeypatch):
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"), starts=starts)
    response = await _post(app, _press("side-chat-0005", "Stuck?"))
    assert response.status_code == 422 and "Not started:" in response.text
    assert starts == [] and app.state.control_db.work_action("side-chat-0005") is None


@pytest.mark.asyncio
async def test_a_refused_start_is_final_for_its_press_and_a_new_press_may_try(
    tmp_path, monkeypatch
):
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"), starts=starts)
    injector = app.state.injector
    real = injector.start_new
    calls: list[str] = []

    async def busy(*args, **kwargs):
        calls.append(kwargs["session_token"])
        return InjectResult(False, "a new session is already starting for this account")

    # A New chat starts the Work's next round only once it started (#4585).
    from agentdeck.web import routes_works

    rounds: list[str] = []
    monkeypatch.setattr(
        routes_works, "start_follow_up_round", lambda app, card: rounds.append(card.work_id)
    )
    monkeypatch.setattr(injector, "start_new", busy)
    refused = await _post(app, _press("side-chat-0006"))
    assert refused.status_code == 409 and "already starting" in refused.text
    assert app.state.control_db.pending_work_side_chats() == []
    assert rounds == []
    replay = await _post(app, _press("side-chat-0006"))
    assert replay.status_code == 409 and "did not start a chat" in replay.text
    assert calls == ["side-chat-0006"]

    monkeypatch.setattr(injector, "start_new", real)
    assert (await _post(app, _press("side-chat-0007"))).status_code == 202
    assert [token for _, _, token in starts] == ["side-chat-0007"]
    assert rounds == [WORK.work_id]
    await injector.stop()


@pytest.mark.asyncio
async def test_a_press_without_a_usable_id_or_account_starts_nothing(tmp_path, monkeypatch):
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"), starts=starts)
    assert (await _post(app, _press("short"))).status_code == 422
    bad = _press("side-chat-0008")
    bad["account_key"] = "codex:nobody"
    assert (await _post(app, bad)).status_code == 422
    assert starts == []


def test_no_account_able_to_start_a_chat_shows_no_control(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from agentdeck.providers import PROVIDERS

    app = _app(tmp_path, monkeypatch)
    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: False)
    html = TestClient(app).get(work_href(WORK.work_id)).text
    assert "data-work-new-chat-open" not in html and "data-work-new-chat" not in html


# --- in the browser --------------------------------------------------------------------------


@pytest.mark.browser
@pytest.mark.asyncio
async def test_new_chat_on_a_phone_adds_no_height_keeps_its_text_and_starts_once(
    tmp_path, monkeypatch
):
    from conftest import async_playwright
    from test_web import _live_server

    checkout = _repo(tmp_path / "checkout")
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=checkout, starts=starts)
    _side_chattable(monkeypatch)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(base + work_href(WORK.work_id))
        opener = page.locator("[data-work-new-chat-open]")
        await opener.wait_for()
        await page.locator("[data-work-side-chat]").wait_for()
        # Shut, New chat and Side chat add no row, on a phone or a narrow one (at 351 px New
        # chat wrapped under the text box and pushed Side chat onto a row of its own, #4199):
        # New chat stays on Send's row, and Side chat ends within the "Goes to" line. Under
        # 340 px New chat joins Side chat there.
        for width in (390, 351, 320):
            await page.set_viewport_size({"width": width, "height": 844})
            box = await page.evaluate(
                """() => {
                    const form = document.querySelector('#work-message');
                    const rect = (sel) => form.querySelector(sel).getBoundingClientRect();
                    const send = rect('.wd-message-send'), open = rect('[data-work-new-chat-open]');
                    const side = rect('[data-work-side-chat]'), to = rect('.wd-message-to');
                    const within = (r) => r.top >= to.top - 1 && r.bottom <= to.bottom + 1;
                    return {
                        newChatOnSendRow: Math.abs(open.top - send.top) < 1,
                        newChatWithinGoesTo: within(open),
                        sideWithinGoesTo: within(side),
                    };
                }"""
            )
            narrow = width < 340
            assert box == {
                "newChatOnSendRow": not narrow,
                "newChatWithinGoesTo": narrow,
                "sideWithinGoesTo": True,
            }, (width, box)
        await page.set_viewport_size({"width": 390, "height": 844})
        assert await page.locator("#work-new-chat").is_hidden()

        await opener.click()
        form = page.locator("#work-new-chat")
        assert await form.is_visible()
        await form.locator("textarea").fill("Check the flaky browser test")
        action_id = await form.locator('input[name="client_action_id"]').input_value()
        assert len(action_id) >= 8

        # A live update of the Work leaves the open box and its text alone.
        app.state.app_state.update_session(
            Session(
                key=f"{ACCOUNT}:third",
                account_key=ACCOUNT,
                session_id="third",
                status=SessionStatus.IDLE,
                last_activity=NOW,
                title="A third chat",
                capabilities=frozenset({Capability.INJECT}),
            )
        )
        app.state.app_state.set_issues(
            f"{ACCOUNT}:third", (IssueRef(WORK.repository, WORK.number),)
        )
        # The Work changing must not wipe the form; the page has no stream since #2864.
        app.state.app_state.bus.publish("sessions")
        assert await form.is_visible()
        assert await form.locator("textarea").input_value() == "Check the flaky browser test"

        # A double press is one start.
        await form.locator(".wd-new-chat-start").dblclick()
        await page.locator("#work-new-chat-slot [data-starting-state]").wait_for(timeout=15000)
        await page.wait_for_function("() => document.querySelector('#work-new-chat').hidden")
        await _settle(app)
        assert [token for _, _, token in starts] == [action_id]

        # Once a scan names it and the collector links it, it is listed on the Work.
        key = _scanned(app, "side1", cwd=checkout)
        app.state.app_state.finalize_work_side_chats()
        app.state.app_state.bus.publish("sessions")
        await page.locator("#work-new-chat-slot a", has_text="Open it").wait_for(timeout=15000)
        # A chat exists, so its first message leaves the box.
        await page.wait_for_function(
            "() => document.querySelector('#work-new-chat textarea').value === ''"
        )
        # The inspector is not a live section since #2864: the next load lists it.
        await page.reload()
        await page.locator(f'#work-inspector [data-wd-leg="{key}"]').wait_for(
            state="attached", timeout=15000
        )
        await browser.close()
    await app.state.injector.stop()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_start_refused_after_it_was_accepted_gives_the_text_back(tmp_path, monkeypatch):
    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.providers import PROVIDERS

    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"))
    tokens: list = []

    async def refuse(account, cwd, message, *, timeout_s, session_token=None, **kw):
        tokens.append(session_token)
        return InjectResult(False, "the account is over its limit")

    monkeypatch.setattr(PROVIDERS["claude_code"], "start_session", refuse)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(base + work_href(WORK.work_id))
        await page.locator("[data-work-new-chat-open]").click()
        form = page.locator("#work-new-chat")
        await form.locator("textarea").fill("A long first message")
        first_id = await form.locator('input[name="client_action_id"]').input_value()
        await form.locator(".wd-new-chat-start").click()
        await page.locator('#work-new-chat-slot [data-starting-state="failed"]').wait_for(
            timeout=15000
        )
        await form.wait_for(state="visible")
        assert await form.locator("textarea").input_value() == "A long first message"
        # Trying again is a new press.
        assert await form.locator('input[name="client_action_id"]').input_value() != first_id
        assert tokens == [first_id]
        await browser.close()
    await app.state.injector.stop()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_keeper_switch_turns_both_ways_on_one_page_and_says_when_it_could_not(
    tmp_path, monkeypatch
):
    """Reviews of a42daf59 and bf4f3bad, on a phone and never reloading: each press shows
    the wake's state and the button that turns it back; a press that could not be saved
    (503) says so and leaves both as they were; a stale page's press shows the real state."""
    from conftest import async_playwright
    from test_web import _live_server

    app = _app(tmp_path, monkeypatch, cwd=tmp_path)
    _parts(app, 20)
    conn = app.state.db._conn
    refuse = (
        "CREATE TEMP TRIGGER refuse BEFORE {} ON work_keepers"
        " BEGIN SELECT RAISE(ABORT, 'disk'); END"
    )
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(base + work_href(WORK.work_id))
        await page.locator("#work-keeper").evaluate("(fold) => { fold.open = true; }")
        result = page.locator("#work-keeper-result")

        async def press(name: str, status: int, receipt: str, text: str) -> None:
            button = page.locator(f"#work-keeper-switch [data-work-keeper-{name}]")
            async with page.expect_response(lambda r: r.url.endswith("/keeper")) as answer:
                await button.click()
            assert (await answer.value).status == status
            # Its own receipt: the previous press may have left one of the same kind.
            shown = result.locator(f'[data-wd-receipt="{receipt}"]').filter(has_text=text)
            await shown.wait_for(timeout=5000)

        async def shows(on: bool) -> None:
            await page.locator(
                "#work-keeper-switch [data-work-keeper-" + ("stop" if on else "start") + "]"
            ).wait_for(timeout=5000)
            assert await page.locator("#work-keeper-switch button").count() == 1
            assert await page.locator("#work-keeper-on").inner_text() == ("on" if on else "off")

        await shows(False)
        await press("start", 200, "sent", "wake is on")
        await shows(True)
        await press("stop", 200, "sent", "wake is off")
        await shows(False)
        # Could not be saved: says so, and the state and button stay as they were.
        conn.execute(refuse.format("INSERT"))
        await press("start", 503, "refused", "unchanged")
        await shows(False)
        conn.execute("DROP TRIGGER refuse")
        await press("start", 200, "sent", "wake is on")
        conn.execute(refuse.format("UPDATE"))
        await press("stop", 503, "refused", "unchanged")
        await shows(True)
        conn.execute("DROP TRIGGER refuse")
        # Stopped elsewhere while this page still says on: the press shows it off.
        assert app.state.db.keeper_off(WORK.work_id)
        await press("stop", 200, "refused", "was not on")
        await shows(False)
        assert app.state.db.keeper_on(WORK.work_id, app.state.db.keeper(WORK.work_id).chat_id)
        await press("start", 409, "refused", "already on")
        await shows(True)
        await browser.close()
    await app.state.injector.stop()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_with_no_chat_to_message_new_chat_still_adds_no_height(tmp_path, monkeypatch):
    from conftest import async_playwright
    from test_web import _live_server

    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"))
    worker = app.state.app_state.sessions[f"{ACCOUNT}:worker"]
    worker.capabilities = frozenset()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 320, "height": 640}, service_workers="block"
        )
        await page.goto(base + work_href(WORK.work_id))
        await page.locator("#work-message [data-wd-no-target]").wait_for()
        # New chat and Side chat share the "no chat" line and never take a row of their own;
        # beside both at 320 px that line's text may wrap once (#4199).
        within = await page.evaluate(
            """() => {
                const form = document.querySelector('#work-message');
                const to = form.querySelector('.wd-message-to').getBoundingClientRect();
                return [...form.querySelectorAll(
                    '[data-work-new-chat-open], [data-work-side-chat]')].map((button) => {
                    const r = button.getBoundingClientRect();
                    return r.top >= to.top - 1 && r.bottom <= to.bottom + 1;
                });
            }"""
        )
        assert within == [True, True], within
        await browser.close()


@pytest.mark.asyncio
async def test_an_account_whose_runtime_is_restarting_stays_offered_and_refuses_until_back(
    tmp_path, monkeypatch
):
    """A page loaded while the runtime restarts still offers Claude (#2975).

    The form is rendered once and never swapped, so dropping the account then dropped it for
    good. It stays, and Start says to try again without spending the press.
    """
    from fastapi.testclient import TestClient

    from agentdeck.providers import PROVIDERS

    checkout = _repo(tmp_path / "checkout")
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=checkout, starts=starts)
    provider = PROVIDERS["claude_code"]
    worker = SimpleNamespace(unreachable=True, available=False)
    monkeypatch.setitem(provider._workers, ACCOUNT, worker)
    monkeypatch.setattr(provider, "can_start_session", lambda account: False)

    html = TestClient(app).get(work_href(WORK.work_id)).text
    assert f'name="account_key" value="{ACCOUNT}"' in html

    refused = await _post(app, _press("side-chat-2975"))
    assert refused.status_code == 409
    assert "try again in a minute" in refused.text
    assert starts == []

    # Back again: the same press starts the chat, since the refusal never recorded it.
    monkeypatch.setattr(provider, "can_start_session", lambda account: True)
    started = await _post(app, _press("side-chat-2975"))
    assert started.status_code == 202, started.text
    assert len(starts) == 1


def test_the_front_page_form_keeps_an_account_whose_runtime_is_restarting(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from agentdeck.providers import PROVIDERS

    checkout = _repo(tmp_path / "checkout")
    app = _app(tmp_path, monkeypatch)
    provider = PROVIDERS["claude_code"]
    worker = SimpleNamespace(unreachable=True, available=False)
    monkeypatch.setitem(provider._workers, ACCOUNT, worker)
    monkeypatch.setattr(provider, "can_start_session", lambda account: False)
    client = TestClient(app)

    form = client.get("/").text.split('class="new-chat"', 1)[1].split("</details>", 1)[0]
    assert f'value="{ACCOUNT}"' in form

    response = client.post(
        "/sessions/new",
        data={"account_key": ACCOUNT, "cwd": str(checkout), "message": "hello"},
        headers={"origin": "http://testserver"},
    )
    assert response.status_code == 422
    assert "try again in a minute" in response.text


# --- the side chat of a working Work (#4199) -------------------------------------------------


def test_the_working_chat_is_a_working_one_first_and_never_a_reviewer():
    from agentdeck.work_side_chat import side_chat_fresh, working_chat

    def chat(key, minutes, *, working=False, reviewer=False):
        return SimpleNamespace(
            session_key=key,
            working=working,
            reviewer=reviewer,
            last_activity=NOW - timedelta(minutes=minutes),
        )

    idle_new, busy_old = chat("idle", 1), chat("busy", 30, working=True)
    assert working_chat([idle_new, busy_old]) is busy_old
    assert working_chat([idle_new, chat("old", 9)]) is idle_new
    assert working_chat([chat("review", 0, working=True, reviewer=True), busy_old]) is busy_old
    assert working_chat([]) is None
    assert side_chat_fresh(NOW - timedelta(minutes=54), now=NOW)
    assert not side_chat_fresh(NOW - timedelta(minutes=56), now=NOW)
    assert not side_chat_fresh(None)


def _side_chattable(monkeypatch, *, refusal=None, seq=9):
    from agentdeck.providers import PROVIDERS

    claude = PROVIDERS["claude_code"]
    cuts: list = []
    monkeypatch.setattr(claude, "fork_refusal", lambda account, session: refusal)

    def newest_fork(account, session):
        if seq is None:
            return None
        cuts.append((session.key, seq))
        return seq, "uuid-9"

    monkeypatch.setattr(claude, "newest_fork", newest_fork)
    monkeypatch.setattr(claude, "fork_settings", lambda account, session: ("claude-x", "high"))
    return cuts


async def _side(app, action_id: str):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            work_href(WORK.work_id) + "/side-chat", data={"client_action_id": action_id}
        )
        await _settle(app)
        return response


def _page(app) -> str:
    from fastapi.testclient import TestClient

    return TestClient(app).get(work_href(WORK.work_id)).text


@pytest.mark.asyncio
async def test_side_chat_copies_the_working_chat_and_is_carried_on_while_fresh(
    tmp_path, monkeypatch
):
    from agentdeck.models import ForkFrom
    from agentdeck.work_message import send

    checkout = _repo(tmp_path / "checkout")
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=checkout, starts=starts)
    forks: list = []
    from agentdeck.providers import PROVIDERS

    async def start_session(account, cwd, message, *, timeout_s, session_token=None, **kw):
        starts.append((str(cwd), message, session_token))
        forks.append(kw.get("fork_from"))
        return InjectResult(True, session_id=f"side{len(starts)}")

    monkeypatch.setattr(PROVIDERS["claude_code"], "start_session", start_session)
    cuts = _side_chattable(monkeypatch)
    state = app.state.app_state
    worker = f"{ACCOUNT}:worker"

    page = await asyncio.to_thread(_page, app)
    button = page.split("data-work-side-chat", 1)[1].split("</button>", 1)[0]
    assert "/side-chat" in button and ">Side chat" in button and "aria-disabled" not in button

    first = await _side(app, "side-ask-0001")
    assert first.status_code == 202, first.text
    assert 'id="work-side-chat-result"' in first.text
    assert (await _side(app, "side-ask-0001")).status_code == 202  # the same press
    assert len(starts) == 1 and cuts == [(worker, 9)]
    cwd, message, token = starts[0]
    assert cwd == str(checkout) and token == "side-ask-0001"
    assert forks == [ForkFrom("worker", "uuid-9")]
    assert message.startswith(
        "You are a side chat of the agent working on eerovil/agentdeck#2388. "
    )
    assert f"/sessions/{worker}/transcript.json" in message
    assert "/api/works/eerovil/agentdeck/2388/message" in message
    assert "only when — the owner asks" in message

    # A second press before the scan names the chat waits on the same start.
    assert (await _side(app, "side-ask-0002")).status_code == 202
    assert len(starts) == 1

    # Once it exists, a press opens it, and the page links to it.
    side = _scanned(app, "side1", cwd=checkout)
    state.bind_session_token("side-ask-0001", side)
    opened = await _side(app, "side-ask-0003")
    assert opened.status_code == 200
    assert opened.headers["HX-Redirect"] == state.chat_path_for_session(side)
    page = await asyncio.to_thread(_page, app)
    assert f'href="{state.chat_path_for_session(side)}" data-work-side-chat>Side chat ↗' in page
    # The page that started it, pressed again, opens it too.
    replayed = await _side(app, "side-ask-0001")
    assert replayed.headers["HX-Redirect"] == state.chat_path_for_session(side)
    # Many other presses on the Work since do not hide it.
    for n in range(25):
        app.state.control_db.reserve_work_action(f"star-press-{n:04d}", WORK.work_id, "star")
    assert (await _side(app, "side-ask-0006")).headers["HX-Redirect"] == (
        state.chat_path_for_session(side)
    )
    assert len(starts) == 1

    # A restarted web process finds the same side chat from what it stored.
    restarted = _app(tmp_path, monkeypatch, cwd=checkout, starts=starts)
    _scanned(restarted, "side1", cwd=checkout)
    again = await _side(restarted, "side-ask-0005")
    assert again.headers["HX-Redirect"] == state.chat_path_for_session(side)
    assert len(starts) == 1

    # It is never a member of the Work, so the Work's messages keep going to its agent, and
    # the side chat can pass the owner's words on.
    assert state.chat_identity_key(side) not in state.work_projection().get(WORK).chat_ids

    class Messages:
        rows: dict = {}

        def load_scheduled_message(self, key):
            return self.rows.get(key)

        def schedule(self, message):
            self.rows[message.id] = message
            return message

    sent = send(state, Messages(), WORK, side, "The owner says: stop after the tests")
    assert sent.chat_id == state.chat_identity_key(worker)

    # Past its freshness the next press copies the working chat again.
    stale = state.sessions[side]
    state.update_session(replace(stale, last_activity=NOW - timedelta(minutes=56)))
    assert (await _side(app, "side-ask-0004")).status_code == 202
    assert len(starts) == 2
    await app.state.injector.stop()


@pytest.mark.asyncio
async def test_two_presses_at_once_start_one_side_chat(tmp_path, monkeypatch):
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"), starts=starts)
    _side_chattable(monkeypatch)
    first, second = await asyncio.gather(_side(app, "side-ask-0101"), _side(app, "side-ask-0102"))
    assert (first.status_code, second.status_code) == (202, 202)
    assert len(starts) == 1
    await app.state.injector.stop()


@pytest.mark.asyncio
async def test_a_side_chat_whose_worker_died_can_be_pressed_again_at_once(tmp_path, monkeypatch):
    """The start was accepted, then its worker exited: the next press starts a new one
    rather than showing that dead start for two minutes. The page's button keeps its action
    id, so a second tap on the same button is that next press, with no reload (#4199)."""
    from agentdeck.providers import PROVIDERS

    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"), starts=starts)
    hold = asyncio.Event()
    hold.set()

    async def start_session(account, cwd, message, *, timeout_s, session_token=None, **kw):
        starts.append(session_token)
        await hold.wait()
        return InjectResult(False, reason="Claude worker exited before session initialization.")

    monkeypatch.setattr(PROVIDERS["claude_code"], "start_session", start_session)
    _side_chattable(monkeypatch)
    assert (await _side(app, "side-ask-0201")).status_code == 202
    assert starts == ["side-ask-0201"]
    press = app.state.control_db.work_action("side-ask-0201")
    assert press.result == "Started a side chat"
    # The same button tapped again: a new start under a new id.
    assert (await _side(app, "side-ask-0201")).status_code == 202
    assert len(starts) == 2 and starts[1] != "side-ask-0201"
    # Another page's button works the same way.
    assert (await _side(app, "side-ask-0202")).status_code == 202
    assert len(starts) == 3 and starts[2] == "side-ask-0202"

    # A start still under way: the same button tapped again answers with it, starting nothing.
    from httpx import ASGITransport, AsyncClient

    hold.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = work_href(WORK.work_id) + "/side-chat"
        for _ in range(2):
            tap = await client.post(path, data={"client_action_id": "side-ask-0203"})
            assert tap.status_code == 202
            for _ in range(50):
                await asyncio.sleep(0)
    assert starts[3:] == ["side-ask-0203"]
    hold.set()
    await _settle(app)
    await app.state.injector.stop()


@pytest.mark.asyncio
async def test_a_side_chat_that_cannot_start_says_why_and_starts_nothing(tmp_path, monkeypatch):
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=_repo(tmp_path / "checkout"), starts=starts)
    _side_chattable(monkeypatch, refusal="Claude workers are not running on this deck right now.")
    page = await asyncio.to_thread(_page, app)
    button = page.split("data-work-side-chat", 1)[1].split("</button>", 1)[0]
    reason = "Claude workers are not running on this deck right now."
    assert f'aria-disabled="true" title="{reason}"' in button
    refused = await _side(app, "side-ask-0010")
    assert refused.status_code == 409 and "Claude workers are not running" in refused.text

    assert (await _side(app, "short")).status_code == 422
    assert starts == []
    # Nothing was reserved, so the same press may go again.
    assert app.state.control_db.work_action("side-ask-0010") is None


@pytest.mark.asyncio
async def test_a_side_chat_with_no_reply_to_copy_starts_empty_and_reads_the_agent(
    tmp_path, monkeypatch
):
    """At a Work's start its chat has no reply to copy yet: the side chat starts empty in the
    same folder, told to read the agent's chat first, and is carried on like a copy (#4314)."""
    from agentdeck.providers import PROVIDERS

    checkout = _repo(tmp_path / "checkout")
    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=checkout, starts=starts)
    forks: list = []

    async def start_session(account, cwd, message, *, timeout_s, session_token=None, **kw):
        starts.append((str(cwd), message, session_token, kw.get("model")))
        forks.append(kw.get("fork_from"))
        return InjectResult(True, session_id=f"side{len(starts)}")

    monkeypatch.setattr(PROVIDERS["claude_code"], "start_session", start_session)
    _side_chattable(monkeypatch, seq=None)
    state = app.state.app_state
    worker = f"{ACCOUNT}:worker"
    page = await asyncio.to_thread(_page, app)
    button = page.split("data-work-side-chat", 1)[1].split("</button>", 1)[0]
    assert "aria-disabled" not in button

    assert (await _side(app, "side-ask-0011")).status_code == 202
    assert (await _side(app, "side-ask-0011")).status_code == 202  # the same press
    assert forks == [None]
    cwd, message, token, model = starts[0]
    assert (cwd, token, model) == (str(checkout), "side-ask-0011", "claude-x")
    assert "You start with no copy of it" in message
    assert f"before your first answer, read `$AGENTDECK_URL/sessions/{worker}/transcript.json`" in (
        message
    )
    assert "/api/works/eerovil/agentdeck/2388/message" in message
    assert "after this copy" not in message
    side = _scanned(app, "side1", cwd=checkout)
    state.bind_session_token("side-ask-0011", side)
    # Nothing was copied, so no source line is recorded for it.
    assert state.chat_fork_source(side) is None
    opened = await _side(app, "side-ask-0012")
    assert opened.headers["HX-Redirect"] == state.chat_path_for_session(side)
    assert len(starts) == 1
    await app.state.injector.stop()


# --- the Work keeper (#4865, #5092) ------------------------------------------------------------

WORKER = f"{ACCOUNT}:worker"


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


@pytest.mark.asyncio
async def test_start_keeper_turns_the_works_hourly_wake_on_and_the_old_step_route_is_gone(
    tmp_path, monkeypatch
):
    from httpx import ASGITransport, AsyncClient

    starts: list = []
    app = _app(tmp_path, monkeypatch, cwd=tmp_path, starts=starts)
    _parts(app, 20)
    pokes: list = []
    app.state.keeper_service = SimpleNamespace(poke=lambda: pokes.append(True))
    url = work_href(WORK.work_id) + "/keeper"
    api = "/api/works/eerovil/agentdeck/2388/keeper/steps"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pressed = await client.post(url, data={"do": "start"})
        assert pressed.status_code == 200, pressed.text
        # The page's switch is redrawn out of band: on, with Stop to turn it back.
        assert 'id="work-keeper-switch" hx-swap-oob="true"' in pressed.text
        assert "data-work-keeper-stop" in pressed.text
        assert "data-work-keeper-start" not in pressed.text
        # No chat is started or handed over: the Work's own chat is woken (#5092).
        assert starts == [] and pokes == [True]
        keeper = app.state.db.keeper(WORK.work_id)
        owner = app.state.app_state.chat_identity_key(WORKER)
        assert (keeper.state, keeper.chat_id) == ("running", owner)
        again = await client.post(url, data={"do": "start"})
        assert again.status_code == 409
        assert (await client.post(url, data={"do": "cap", "cap": "1"})).status_code == 422
        # The old step route tells a caller how to file and recover instead.
        gone = await client.post(api, json={"step": "a", "title": "A", "body": "B", "from": "t"})
        assert gone.status_code == 410 and "gh issue list --state all" in gone.text
        listed = (await client.get(api)).json()
        assert (listed["keeper"], listed["open"]) == ("running", 1)
        assert listed["steps"][0]["issue"] == "eerovil/agentdeck#20"
        assert (listed["parts_read"], listed["parts_fresh"]) == (True, True)
        assert "note" not in listed
        # An unread list is not an empty one: no count, and a note to read the parts live.
        _parts(app, read=False)
        unread = (await client.get(api)).json()
        assert (unread["open"], unread["steps"], unread["parts_read"]) == (None, [], False)
        assert "holds no list" in unread["note"]
        assert "repos/eerovil/agentdeck/issues/2388/sub_issues" in unread["note"]
        # A stale empty list says it is old; a fresh empty one is a real zero.
        _parts(app, fresh=False)
        stale = (await client.get(api)).json()
        assert (stale["open"], stale["parts_read"], stale["parts_fresh"]) == (0, True, False)
        assert "older read" in stale["note"]
        _parts(app)
        empty = (await client.get(api)).json()
        assert (empty["open"], empty["parts_fresh"]) == (0, True) and "note" not in empty
        _parts(app, 20)
        # A write that fails is never shown as the opposite state: Stop leaves it running
        # and says unchanged, never "was not on"; Start likewise never says "already on".
        conn = app.state.db._conn
        conn.execute(
            "CREATE TEMP TRIGGER refuse BEFORE UPDATE ON work_keepers"
            " BEGIN SELECT RAISE(ABORT, 'disk'); END"
        )
        failed = await client.post(url, data={"do": "stop"})
        assert failed.status_code == 503 and "unchanged" in failed.text
        assert failed.headers["x-agentdeck-refusal"] == "1"
        assert "not on" not in failed.text
        assert app.state.db.keeper(WORK.work_id).state == "running"
        conn.execute("DROP TRIGGER refuse")
        assert (await client.post(url, data={"do": "stop"})).status_code == 200
        assert app.state.db.keeper(WORK.work_id).state == "stopped"
        conn.execute(
            "CREATE TEMP TRIGGER refuse BEFORE INSERT ON work_keepers"
            " BEGIN SELECT RAISE(ABORT, 'disk'); END"
        )
        failed = await client.post(url, data={"do": "start"})
        assert failed.status_code == 503 and "unchanged" in failed.text
        assert failed.headers["x-agentdeck-refusal"] == "1"
        assert "already on" not in failed.text
        assert app.state.db.keeper(WORK.work_id).state == "stopped"
        conn.execute("DROP TRIGGER refuse")
        assert (await client.post(url, data={"do": "start"})).status_code == 200


@pytest.mark.asyncio
async def test_an_epics_chat_picks_for_its_parts_question_and_its_page_points_there(
    tmp_path, monkeypatch
):
    """#4980, #5435: the same child box is actionable from the epic with advice.
    Any epic's chat, whether its hourly wake is on or not (#5092)."""
    from httpx import ASGITransport, AsyncClient

    from agentdeck import step_questions
    from agentdeck.models import InteractionOption, InteractionQuestion, PendingInteraction
    from agentdeck.providers import PROVIDERS

    app = _app(tmp_path, monkeypatch, cwd=tmp_path)
    state = app.state.app_state
    _parts(app, 20)
    api = "/api/works/eerovil/agentdeck/2388/keeper"
    box = PendingInteraction(
        id="ask-1",
        kind="question",
        thread_id="step",
        turn_id=None,
        title="Pick",
        decisions=(),
        questions=(
            InteractionQuestion(
                id="q-colour",
                header="Colour",
                prompt="Which colour?",
                options=(InteractionOption("Red"), InteractionOption("Blue")),
            ),
        ),
        dismissible=True,
    )
    shown: dict = {}
    monkeypatch.setattr(
        PROVIDERS["claude_code"],
        "pending_interaction",
        lambda _account, session: shown.get(session.key),
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        token = "tok-epic"
        keeper_leg = WORKER
        state.bind_session_token(token, keeper_leg)
        # What the runtime restates to a reloaded Codex chat is the token taken here (#5703).
        assert app.state.db.token_of_session(keeper_leg) == token
        step_leg = _scanned(app, "step20", cwd=tmp_path)
        state.set_issues(step_leg, (IssueRef(WORK.repository, 20),))
        key = step_questions.question_key(box, box.questions[0])
        advice = {"step": "#20", "question_key": key, "option": "Blue", "why": "Matches A."}

        # No question yet, a stranger, a step that is not this Work's, an option not offered.
        unasked = await client.put(api + "/advice", json={**advice, "from": token})
        assert unasked.status_code == 409
        shown[step_leg] = box
        assert (await client.put(api + "/advice", json={**advice, "from": "x"})).status_code == 403
        stray = {**advice, "step": "#21", "from": token}
        assert (await client.put(api + "/advice", json=stray)).status_code == 409
        shown[step_leg] = replace(box, questions=(replace(box.questions[0], secret=True),))
        secret = {
            **advice,
            "from": token,
            "question_key": step_questions.question_key(box, shown[step_leg].questions[0]),
        }
        assert (await client.put(api + "/advice", json=secret)).status_code == 422
        shown[step_leg] = box
        wrong = {**advice, "option": "Green", "from": token}
        assert (await client.put(api + "/advice", json=wrong)).status_code == 422
        # Just linked (#5124): the held list lags, but the part's own record names this epic
        # as its open parent, as the overview reads it; a part under another issue is not.
        _parts(app, 99)
        overview = SimpleNamespace(open_parents={"github_issue:eerovil/agentdeck#20": "x"})

        async def current():
            return overview

        real_overview = getattr(app.state, "work_overview", None)
        app.state.work_overview = SimpleNamespace(current=current)
        elsewhere = await client.put(api + "/advice", json={**advice, "from": token})
        assert elsewhere.status_code == 409
        overview.open_parents = {"github_issue:eerovil/agentdeck#20": WORK.work_id.upper()}
        saved = await client.put(api + "/advice", json={**advice, "from": token})
        assert saved.status_code == 200, saved.text
        # A closed part under this open epic is no open step.
        held = app.state.issues.cached_issues
        step_ref = (WORK.repository, 20)
        app.state.issues.cached_issues = lambda refs: {
            **held(refs),
            **{ref: {"state": "CLOSED"} for ref in refs if ref == step_ref},
        }
        shut = await client.put(api + "/advice", json={**advice, "from": token})
        assert shut.status_code == 409, shut.text
        # A part whose own record is read decides, the held list (it lists #20) does not:
        # under no open parent it is refused; naming this epic it is accepted before the
        # overview has read it.
        overview.open_parents = {}
        epic_url = f"https://api.github.com/repos/{WORK.repository}/issues/{WORK.number}"
        for record, status in (
            ({"state": "OPEN"}, 409),
            ({"state": "OPEN", "parent": "https://api.github.com/repos/o/r/issues/1"}, 409),
            ({"state": "OPEN", "parent": epic_url}, 200),
        ):
            app.state.issues.cached_issues = lambda refs, record=record: {
                **held(refs),
                **{ref: record for ref in refs if ref == step_ref},
            }
            read = await client.put(api + "/advice", json={**advice, "from": token})
            assert read.status_code == status, (record, read.text)
        app.state.issues.cached_issues = held
        # Moved under another issue: the held list still has it, the overview decides.
        _parts(app, 20)
        overview.open_parents = {"github_issue:eerovil/agentdeck#20": "github_issue:o/r#1"}
        moved = await client.put(api + "/advice", json={**advice, "from": token})
        assert moved.status_code == 409
        app.state.work_overview = real_overview

        # The step's box shows the pick; the keeper's page lists the question and links there.
        parts = step_questions.view_parts(app, state.sessions[step_leg], box)
        assert dict(parts["advice"])["q-colour"].option == "Blue"
        assert parts["step_questions"] == ()

        def link():
            _parts(app, 20)
            read = app.state.issues.cached_issues
            app.state.issues.cached_issues = lambda refs: {
                **read(refs),
                **{r: {"state": "OPEN", "parent": epic_url} for r in refs if r == step_ref},
            }

        link()
        [listed] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert listed.step == "#20" and listed.box == box
        assert dict(listed.picks)["q-colour"].option == "Blue"
        assert listed.href == state.chat_path_for_session(step_leg)
        # A closed or unread epic has no parts to pick for: no list, no saved pick.
        for epic in ("CLOSED", None):
            _parts(app, 20, epic=epic)
            assert step_questions.for_keeper(app, state.sessions[keeper_leg]) == ()
            closed = await client.put(api + "/advice", json={**advice, "from": token})
            assert closed.status_code == 409, closed.text
        link()
        page = await client.get(state.chat_path_for_session(keeper_leg))
        assert page.status_code == 200
        panel = page.text.split('id="step-questions-slot"')[1].split("</section>")[0]
        assert "Which colour?" in panel and f'href="{listed.href}"' in panel
        assert "Blue" in panel and f'hx-post="/sessions/{step_leg}/interaction"' in panel
        assert key in panel and "1 question left" in panel
        url = f"/sessions/{step_leg}/interaction"
        data = {
            "epic_target": list(listed.target),
            "box_scope": "epic",
            "interaction_id": box.id,
            "key__q-colour": key,
            "answer__q-colour": "Blue",
        }
        provider = PROVIDERS["claude_code"]
        monkeypatch.setattr(provider, "runtime_unreachable", lambda *_: True)
        with monkeypatch.context() as patch:
            patch.setattr(provider, "interactions_unknown", lambda _: True)
            assert step_questions.for_keeper(app, state.sessions[keeper_leg])[0].box == box
            shown.pop(step_leg)
            [unknown] = step_questions.for_keeper(app, state.sessions[keeper_leg])
            assert unknown.href == listed.href and unknown.prompt == "Couldn’t check questions"
            assert unknown.box is None
            patch.setattr(provider, "interactions_unknown", lambda _: False)
            assert not step_questions.for_keeper(app, state.sessions[keeper_leg])
            patch.setattr(app.state.assistant, "accounts", [])
            assert step_questions.for_keeper(app, state.sessions[keeper_leg]) == (unknown,)
        changed = replace(box.questions[0], options=(InteractionOption("Green"),))
        shown[step_leg] = replace(box, questions=(changed,))
        assert not step_questions.advice_for(app.state.db, step_leg, shown[step_leg])
        assert (await client.post(url, data=data)).status_code == 409
        # Same IDs after waiting for the lock, but a different set of choices.
        changed_box = shown[step_leg]
        shown[step_leg] = box
        original = step_questions.admit

        async def change_while_waiting(*args):
            gate = await original(*args)
            shown[step_leg] = changed_box
            return gate

        monkeypatch.setattr(step_questions, "admit", change_while_waiting)
        assert (await client.post(url, data=data)).status_code == 409
        monkeypatch.setattr(step_questions, "admit", original)
        shown[step_leg] = box
        assert (
            await client.post(url, data={**data, "epic_target": [*listed.target[:-1], keeper_leg]})
        ).status_code == 409
        _parts(app, 20)
        assert (await client.post(url, data=data)).status_code == 409
        link()
        # A secret, an approval or a form still gets its link, with nothing of its own shown.
        hidden = replace(box.questions[0], prompt="Paste the API key", secret=True)
        shown[step_leg] = replace(box, questions=(hidden,))
        [masked] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert masked.prompt == step_questions.SECRET_PROMPT and masked.href == listed.href
        assert masked.box is None and not masked.picks
        shown[step_leg] = replace(box, kind="command_approval", title="Run make deploy")
        [approval] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert approval.prompt == "your approval is needed: Run make deploy"
        shown[step_leg] = replace(box, kind="mcp_form", title="")
        [form] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert (form.prompt, form.href) == ("a form is needed", listed.href)

        # A new asking of the same text is a new question: the old pick does not follow it.
        shown[step_leg] = replace(box, questions=(replace(box.questions[0], id="q-colour-2"),))
        [fresh] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert not fresh.picks
        shown[step_leg] = box
        monkeypatch.setattr(provider, "forget_held_interaction", lambda *_: shown.pop(step_leg))
        held_response = await client.post(url, data=data)
        assert held_response.status_code == 200, held_response.text
        assert "Queued" in held_response.text and "held-messages" not in held_response.text
        [queued] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert queued.prompt.startswith("Queued") and "Blue" not in repr(queued)
        assert app.state.scheduled_messages.cancel(queued.status_id, listed.target[3])
        [cancelled] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert cancelled.prompt.startswith("Cancelled")
        shown[step_leg] = box
        assert (await client.post(url, data=data)).status_code == 200
        [retry] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert app.state.db.fail_waiting_scheduled_message(retry.status_id, "private reason")
        [failed] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert failed.prompt.startswith("Delivery failed") and "private reason" not in repr(failed)
        shown[step_leg] = box
        sent = []

        async def accept(account, session, interaction_id, *, answers, decision):
            sent.append((session.key, answers))
            return InjectResult(True, "")

        monkeypatch.setattr(provider, "runtime_unreachable", lambda *_: False)
        monkeypatch.setattr(provider, "answer_interaction", accept)
        current = state.sessions[step_leg]
        state.update_session(
            replace(current, capabilities=current.capabilities | {Capability.INTERACT})
        )

        async def uncertain(*args, **kwargs):
            return InjectResult(False, write_uncertain=True)

        with monkeypatch.context() as patch:
            patch.setattr(provider, "answer_interaction", uncertain)
            assert (await client.post(url, data=data)).status_code == 504
            assert failed in step_questions.for_keeper(app, state.sessions[keeper_leg])
        other = replace(box.questions[0], id="q2")
        shown[step_leg] = replace(box, id="questions-next", questions=(*box.questions, other))
        answered = await client.post(url, data={**data, "interaction_id": "questions-previous"})
        assert answered.status_code == 200, answered.text
        assert "key__q2" in answered.text and "key__q-colour" not in answered.text
        assert sent == [(step_leg, {"q-colour": ["Blue"]})]
        assert not list(step_questions.notices(app.state.db, listed.target))
        fixed = replace(box, id="call_9:0", dismissible=False)
        shown[step_leg] = fixed
        post = {
            **data,
            "interaction_id": fixed.id,
            "box_content": fixed.fingerprint(),
            "key__q-colour": step_questions.question_keys(fixed)["q-colour"],
        }
        assert (await client.post(url, data={**post, "box_content": "stale"})).status_code == 409
        with monkeypatch.context() as patch:
            patch.setattr(provider, "runtime_unreachable", lambda *_: True)
            assert (await client.post(url, data=post)).status_code == 200
        [queued] = step_questions.for_keeper(app, state.sessions[keeper_leg])
        assert app.state.scheduled_messages.cancel(queued.status_id, listed.target[3])
        shown[step_leg] = fixed
        child_post = {"interaction_id": fixed.id, "answer__q-colour": "Blue"}
        assert (await client.post(url, data=child_post)).status_code == 200
        assert not list(step_questions.notices(app.state.db, listed.target))
        assert len(sent) == 2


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
