"""Starting a new Work from the deck (#2415): its issue is filed at once.

The route reserves the press's client action id before anything reaches GitHub, saves any
attachments on the deck (never on GitHub, #4135), then creates the issue with the canonical
ownership label (and the spec-only label when asked) as the repository owner's non-human
authority. A failed save files nothing; a create that ended without proof either way is never
made again.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import errno
import json
import os
import stat
import time
from types import SimpleNamespace

import pytest

from agentdeck import gh_cli, new_work
from agentdeck.models import IssueRef
from agentdeck.poller_ops import BoardScope, BoardView

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

AGENTDECK = BoardScope(
    instance="agentdeck",
    org="eerovil",
    ownership_label="agent",
    ownership_labels=("agent", "claude"),
    spec_only_label="spec-only",
    issue_repositories=("eerovil/agentdeck",),
    artifact_repositories=("eerovil/agent-evidence",),
)
TRAILHEAD = BoardScope(
    instance="trailhead",
    org="Northwind",
    ownership_label="claude",
    ownership_labels=("claude",),
    spec_only_label="spec-only",
    issue_repositories=("Northwind/store", "Northwind/docker", "Northwind/issues"),
    artifact_repositories=("Northwind/issues",),
    # The tracker holds no code: its cards are worked in docker's checkout.
    borrowed_workspaces=(("Northwind/issues", "Northwind/docker"),),
)
MINECRAFT = BoardScope(
    instance="minecraft",
    org="eerovil",
    ownership_label="claude",
    ownership_labels=("claude",),
    issue_repositories=("eerovil/game-mod",),
)
BOARD = BoardView(scopes=(AGENTDECK, TRAILHEAD, MINECRAFT))


# --- which repositories, and what filing there needs ---------------------------------------------

def test_targets_are_every_issue_repository_with_its_own_projects_labels():
    found = {target.repository: target for target in new_work.targets(BOARD)}

    assert sorted(found) == sorted(
        [
            "eerovil/agentdeck",
            "Northwind/store",
            "Northwind/docker",
            "Northwind/issues",
            "eerovil/game-mod",
        ]
    )
    # A project's new Work lands on its own tracker, not the sorted-first docker (#3882);
    # a project with no tracker on its first repository.
    assert sorted(item for item, target in found.items() if target.project_default) == [
        "Northwind/issues", "eerovil/agentdeck", "eerovil/game-mod"
    ]
    deck = found["eerovil/agentdeck"]
    # The first ownership label is the canonical one for creating an issue.
    assert (deck.ownership_label, deck.spec_only_label) == ("agent", "spec-only")
    assert found["eerovil/game-mod"].spec_only_label == ""


def test_a_repository_is_matched_without_regard_to_case_and_keeps_its_own_spelling():
    options = new_work.targets(BOARD)

    assert new_work.target_for(options, " northwind/STORE ").repository == (
        "Northwind/store"
    )
    assert new_work.target_for(options, "eerovil/unknown") is None
    assert new_work.target_for(options, None) is None


def test_a_chat_defaults_to_the_first_registered_issue_a_poller_manages():
    options = new_work.targets(BOARD)
    issues = (
        IssueRef("someone/elsewhere", 3),
        IssueRef("EEROVIL/agentdeck", 2400),
        IssueRef("Northwind/store", 9),
    )

    assert new_work.default_repository(options, issues) == "eerovil/agentdeck"
    assert new_work.default_repository(options, ()) == ""


def test_attachment_names_are_made_unique_within_one_filing():
    assert new_work.unique_names(["image.png", "image.png", "IMAGE.png", "notes", "notes"]) == [
        "image.png", "image-2.png", "IMAGE-3.png", "notes", "notes-2",
    ]


def test_the_body_names_each_file_and_says_where_to_read_it(monkeypatch):
    monkeypatch.setenv("AGENTDECK_PUBLIC_URL", "https://deck.example")
    kept = (
        new_work.Kept("a b.png", "/deck/files/x/a b.png"),
        new_work.Kept("log.txt", "/deck/files/x/log.txt"),
    )

    body = new_work.compose_body(
        "Chart labels overlap\n\nOn the phone.",
        kept=kept,
        chat_url="https://deck.example/chats/abc",
    )

    assert body.startswith("Chart labels overlap\n\nOn the phone.")
    assert "Started from [this chat](https://deck.example/chats/abc)" in body
    assert "Kept on the deck, not on GitHub." in body
    link = "https://deck.example/deck/files/x/a%20b.png"
    assert f"- [a b.png]({link}) `/deck/files/x/a b.png`" in body
    assert "- [log.txt](https://deck.example/deck/files/x/log.txt) `/deck/files/x/log.txt`" in body
    # GitHub cannot fetch from the deck's private address: no picture to show broken.
    assert "![" not in body


def test_a_body_with_no_public_address_still_gives_the_path():
    body = new_work.compose_body("Text", kept=(new_work.Kept("a.png", "/deck/a.png"),))

    assert "- `/deck/a.png`" in body and "](" not in body


def test_a_body_without_a_chat_or_files_is_just_the_text():
    assert new_work.compose_body("  Only this  ") == "Only this\n"


# --- the route ---------------------------------------------------------------------------------

class _Gh:
    """``gh_cli.run_once`` as the filing calls it, answering from a script."""

    def __init__(self, *answers):
        self.calls: list[tuple[list[str], bytes | None, object]] = []
        self.answers = list(answers)
        # Set by a test that holds the create until something else happened first.
        self.gate = None

    async def __call__(self, argv, *, timeout, stdin=None, repo=None, owner=None):
        self.calls.append((list(argv), stdin, repo))
        if self.answers:
            answer = self.answers.pop(0)
        elif argv[1:4] == ["api", "-X", "POST"]:
            if self.gate is not None:
                await self.gate.wait()
            url = "https://github.com/eerovil/agentdeck/issues/77"
            answer = (0, json.dumps({"number": 77, "html_url": url}).encode(), b"")
        else:
            raise AssertionError(f"unexpected gh call: {argv}")
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _app(tmp_path, monkeypatch, *, gh: _Gh | None = None, board=BOARD):
    from test_web import _app_with_state

    app = _app_with_state(tmp_path)
    monkeypatch.setattr(app.state.issues, "read_board", lambda: board)
    monkeypatch.setattr(new_work.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(new_work, "FILES_ROOT", tmp_path / "new-work-files")
    gh = gh or _Gh()
    monkeypatch.setattr(gh_cli, "run_once", gh)
    return app, gh


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


def _file(client, *, message="Chart labels overlap on phone\n\nUnder 400px.",
          repository="eerovil/agentdeck", spec_only=True, action_id="press-0001",
          files=None, query="", **headers):
    data = {"message": message, "repository": repository, "client_action_id": action_id}
    if spec_only:
        data["spec_only"] = "1"
    return client.post(f"/works/new{query}", data=data, files=files, headers=headers)


def _creates(gh):
    return [call for call in gh.calls if call[0][1:4] == ["api", "-X", "POST"]]


def _labels(call):
    return json.loads(call[1])["labels"]


def _router(filed: list | None = None, filing: list | None = None):
    """The Work router as the route uses it: starting on the ownership label."""
    import contextlib

    @contextlib.contextmanager
    def held(repository):
        if filing is not None:
            filing.append(("held", repository))
        yield
        if filing is not None:
            filing.append(("released", repository))

    return SimpleNamespace(
        starts_on=lambda repository, labels: "agent" if "agent" in labels else "",
        filing=held,
        note_filed=lambda *args, assignee="": (
            filed.append((*args, assignee)) or True if filed is not None else True
        ),
    )


def test_a_filing_creates_the_issue_with_one_request_and_answers_with_the_link(
    tmp_path, monkeypatch
):
    app, gh = _app(tmp_path, monkeypatch)

    response = _file(_client(app))

    assert response.status_code == 200
    assert response.headers["X-AgentDeck-New-Work"] == "filed"
    assert 'data-new-work-receipt="sent"' in response.text
    # No Work router starts it here: the Poller does, and no chat link is offered.
    assert "the Work card appears after the Poller" in response.text
    assert "data-new-work-chat" not in response.text
    assert "https://github.com/eerovil/agentdeck/issues/77" in response.text
    # One REST request, not `gh issue create`'s repository and label lookups (#3590).
    ((argv, stdin, repo),) = gh.calls
    assert argv == [
        "/usr/bin/gh", "api", "-X", "POST", "repos/eerovil/agentdeck/issues", "--input", "-",
    ]
    assert repo == "eerovil/agentdeck"
    assert json.loads(stdin) == {
        "title": "Chart labels overlap on phone",
        "body": "Chart labels overlap on phone\n\nUnder 400px.\n",
        "labels": ["agent", "spec-only"],
    }
    (press,) = app.state.control_db.load_work_actions("new-work:eerovil/agentdeck")
    assert (press.action, press.state) == ("new_work", "sent")
    assert press.result == "https://github.com/eerovil/agentdeck/issues/77"


def test_a_filing_assigns_this_decks_person_where_another_deck_takes_unassigned(
    tmp_path, monkeypatch
):
    """#3731: filed already this deck's, or the deck that takes unassigned issues starts it."""
    app, gh = _app(tmp_path, monkeypatch)
    app.state.deck_claims = lambda repository, assignee: assignee == "me"
    monkeypatch.setattr("agentdeck.poller_engine.github_authority.deck_person", lambda: "me")

    assert _file(_client(app)).status_code == 200

    ((_argv, stdin, _repo),) = _creates(gh)
    assert json.loads(stdin)["assignees"] == ["me"]


def test_a_secret_is_never_filed_as_an_issue(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    response = _file(_client(app), message="/secret TOKEN hunter2")
    assert response.status_code == 422
    assert "hunter2" not in response.text
    assert _creates(gh) == []


async def _post_and_settle(app, **fields):
    """File through the app's own loop, then let the early start settle (#3590)."""
    import httpx

    from agentdeck.web import routes_works

    data = {
        "message": "Chart labels overlap on phone\n\nUnder 400px.",
        "repository": "eerovil/agentdeck",
        "client_action_id": "press-0001",
        "spec_only": "1",
        **fields,
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/works/new", data=data)
        await asyncio.gather(*list(routes_works._EARLY_STARTS))
        replay = await client.post("/works/new", data=data)
    return response, replay


async def test_the_agent_starts_before_github_answers_and_the_receipt_links_its_chat(
    tmp_path, monkeypatch
):
    """#3590: the start runs while the issue is created, then is bound to the new Work."""
    from agentdeck import work_start

    app, gh = _app(tmp_path, monkeypatch)
    filing: list = []
    app.state.work_router = _router(filing=filing)
    gh.gate = asyncio.Event()
    early = object()
    calls: list = []

    async def start_before_issue(app_, repository, *, request, press, choice):
        # GitHub has not answered yet: the create waits on this very start.
        assert choice is None  # nothing picked: the deck chooses, as before #4181
        calls.append(("start", repository, request, press, len(_creates(gh))))
        gh.gate.set()
        return early

    async def bind_before_issue(app_, started, ref, *, url, labels, on_refused, reserved, filed_at):
        # D19: the router is held only for the create; the Work's own start is reserved.
        held = filing[-1][0] == "held"
        spent = app.state.control_db.work_action(work_start.start_action_id(ref.work_id))
        calls.append(("bind", started, ref.work_id, url, list(labels), held, reserved, bool(spent)))
        return "started"

    monkeypatch.setattr(work_start, "start_before_issue", start_before_issue)
    monkeypatch.setattr(work_start, "bind_before_issue", bind_before_issue)

    response, replay = await asyncio.wait_for(_post_and_settle(app), 5)

    assert response.status_code == 200
    assert "Filed eerovil/agentdeck#77 — its Work is starting" in response.text
    link = 'href="/works/github_issue:eerovil%2Fagentdeck%2377/chat" data-new-work-chat'
    assert link in response.text and ">issue</a>" in response.text
    body = "Chart labels overlap on phone\n\nUnder 400px.\n"
    assert calls == [
        ("start", "eerovil/agentdeck", body, "press-0001", 1),
        (
            "bind",
            early,
            "github_issue:eerovil/agentdeck#77",
            "https://github.com/eerovil/agentdeck/issues/77",
            ["agent", "spec-only"],
            False,
            True,
            True,
        ),
    ]
    # The router's own starts in the repository wait until the Work's start is recorded.
    assert filing == [("held", "eerovil/agentdeck"), ("released", "eerovil/agentdeck")]
    # A replay answers with the same link and starts nothing more.
    assert "Already filed" in replay.text and link in replay.text
    assert len(calls) == 2 and len(_creates(gh)) == 1


@pytest.mark.parametrize("policy", [False, True, None])
async def test_with_no_early_start_the_work_starts_once_the_issue_exists(
    tmp_path, monkeypatch, policy
):
    """No account or spare could start early: the usual start, as #3371 made it."""
    from agentdeck import work_start
    from agentdeck.web import routes_works

    app, _gh = _app(tmp_path, monkeypatch)
    filed: list = []
    app.state.work_router = _router(filed=filed)

    monkeypatch.setattr(work_start, "codex_policy", lambda *args: policy)
    calls = []

    async def start_before_issue(*_args, **_kwargs):
        calls.append(True)
        return None

    monkeypatch.setattr(work_start, "start_before_issue", start_before_issue)
    # Filed to this deck's person, which the router's start is told too (#4455).
    monkeypatch.setattr(routes_works, "own_assignee", lambda repository, claims: "me")

    response, _replay = await _post_and_settle(app)

    assert "its Work is starting" in response.text and "data-new-work-chat" in response.text
    assert calls == ([True] if policy is False else [])
    assert filed == [("eerovil/agentdeck", 77, ["agent", "spec-only"], "me")]


def _startable(app, monkeypatch):
    """The deck may start chats, its Claude account and a Codex one may start one now, and
    its Work router starts Works in eerovil/agentdeck only: elsewhere a Poller worker does."""
    from agentdeck.models import Account
    from agentdeck.providers import PROVIDERS

    object.__setattr__(app.state.config.inject, "enabled", True)
    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: True)
    monkeypatch.setattr(PROVIDERS["codex"], "can_start_session", lambda account: True)
    if not any(account.provider_id == "codex" for account in app.state.accounts):
        app.state.accounts = [
            *app.state.accounts, Account("codex:cx", "codex", "cx", app.state.accounts[0].root)
        ]
    router = _router()
    router.starts_on = lambda repository, labels: (
        "agent" if repository.lower() == "eerovil/agentdeck" and "agent" in labels else ""
    )
    app.state.work_router = router


@pytest.mark.parametrize("mixed", [True, False])
@pytest.mark.parametrize("outage", [True, False])
async def test_mixed_start_waits_when_the_explicit_choice_cannot_be_saved(
    tmp_path, monkeypatch, mixed, outage
):
    from agentdeck import work_start

    app, _gh = _app(tmp_path, monkeypatch)
    _startable(app, monkeypatch)
    filed = []
    app.state.work_router = _router(filed=filed)
    stopped = []

    async def early(*args, **kwargs):
        return object()

    async def stop(*args, filed):
        stopped.append(filed)

    monkeypatch.setattr(work_start, "start_before_issue", early)
    monkeypatch.setattr(work_start, "stop_before_issue", stop)
    monkeypatch.setattr(work_start, "codex_policy", lambda *args: mixed)
    db = app.state.control_db
    monkeypatch.setattr(db, "record_work_start_choice", lambda *args: False)
    action = work_start.start_action_id("github_issue:eerovil/agentdeck#77")
    original = db.reserve_work_action
    if outage:
        monkeypatch.setattr(
            db,
            "reserve_work_action",
            lambda key, *args: None if key == action else original(key, *args),
        )
    response, _ = await _post_and_settle(app, effort="high")
    assert "start blocked" in response.text
    assert stopped == ([] if mixed else [True])
    assert not filed
    if outage:
        from test_work_start import fake_app

        from agentdeck.db import Db

        recovered = Db(db.path)
        backstop, _, injector = fake_app(tmp_path)
        backstop.state.control_db = recovered
        assert (
            await work_start.start_work_agent(backstop, "eerovil/agentdeck", 77)
            == "already started"
        )
        assert not injector.calls
        assert recovered.work_action(action).outcome is None
        recovered.close()
    assert db.work_action(action).outcome is None


async def test_a_picked_account_and_model_start_the_agent_and_stay_with_the_work(
    tmp_path, monkeypatch
):
    """#4181: Edit advanced's pick reaches the early start and is saved under the Work."""
    from agentdeck import work_start
    from agentdeck.db import StartChoice
    from agentdeck.providers import PROVIDERS

    app, _gh = _app(tmp_path, monkeypatch)
    _startable(app, monkeypatch)
    app.state.work_router = _router()
    picks: list = []

    async def start_before_issue(app_, repository, *, request, press, choice):
        picks.append(choice)
        return None

    monkeypatch.setattr(work_start, "start_before_issue", start_before_issue)

    response, replay = await _post_and_settle(
        app, account_key="claude_code:test", model="opus", effort="high"
    )

    assert response.status_code == 200, response.text
    picked = StartChoice("claude_code:test", "opus", "high")
    assert picks == [picked]
    # A resend of the same press is a replay, even once the picked account cannot start:
    # it answers what was filed and starts nothing more.
    assert "Already filed" in replay.text
    monkeypatch.setattr(PROVIDERS["claude_code"], "can_start_session", lambda account: False)
    _response, late = await _post_and_settle(
        app, account_key="claude_code:test", model="opus", effort="high"
    )
    assert late.status_code == 200 and "Already filed" in late.text
    assert picks == [picked]
    work_id = "github_issue:eerovil/agentdeck#77"
    assert app.state.control_db.work_start_choice(work_id) == picked
    # Nothing picked saves nothing: the Work's starts choose for themselves.
    assert app.state.control_db.work_start_choice("github_issue:eerovil/agentdeck#78") is None


async def test_a_codex_account_its_project_names_may_be_picked(tmp_path, monkeypatch):
    """#4181: a Codex account, with Codex's own model and effort, is a pick too."""
    from agentdeck import work_start
    from agentdeck.db import StartChoice

    app, _gh = _app(tmp_path, monkeypatch)
    _startable(app, monkeypatch)
    app.state.work_router = _router()
    picks: list = []

    async def start_before_issue(app_, repository, *, request, press, choice):
        picks.append(choice)
        return None

    monkeypatch.setattr(work_start, "start_before_issue", start_before_issue)

    response, _replay = await _post_and_settle(
        app, account_key="codex:cx", model="gpt-6-sol", effort="ultra"
    )

    assert response.status_code == 200, response.text
    assert picks == [StartChoice("codex:cx", "gpt-6-sol", "ultra")]
    # The project's own model (#4723) fills a press that picked none, never a Codex pick.
    from agentdeck import poller_ops

    monkeypatch.setattr(poller_ops, "work_models", lambda root: {"eerovil/agentdeck": "sonnet"})
    await _post_and_settle(app, client_action_id="press-0002", account_key="codex:cx")
    await _post_and_settle(app, client_action_id="press-0003")
    assert picks[1:] == [StartChoice("codex:cx"), StartChoice(model="sonnet")]


@pytest.mark.parametrize(
    ("field", "value", "why", "repository"),
    [
        ("account_key", "claude_code:nobody", "may not start a Work in eerovil/agentdeck now",
         "eerovil/agentdeck"),
        ("model", "gpt-9", "the model “gpt-9” is not offered", "eerovil/agentdeck"),
        ("effort", "ludicrous", "the effort “ludicrous” is not offered", "eerovil/agentdeck"),
        # A model or effort is the picked account's provider's own: none of Claude's on Codex.
        ({"account_key": "codex:cx", "model": "opus"}, None, "the model “opus” is not offered",
         "eerovil/agentdeck"),
        ({"account_key": "claude_code:test", "effort": "ultra"}, None,
         "the effort “ultra” is not offered", "eerovil/agentdeck"),
        # A Poller worker starts this Work and never reads a pick: refused, not dropped.
        ("model", "opus", "is started by its Poller", "Northwind/store"),
    ],
)
def test_a_pick_the_work_cannot_run_on_files_nothing(
    tmp_path, monkeypatch, field, value, why, repository
):
    app, gh = _app(tmp_path, monkeypatch)
    _startable(app, monkeypatch)
    client = _client(app)
    data = {
        "message": "Chart labels overlap",
        "repository": repository,
        "client_action_id": "press-0001",
        **(field if isinstance(field, dict) else {field: value}),
    }

    response = client.post("/works/new", data=data)

    assert response.status_code == 422 and why in response.text
    assert gh.calls == []
    assert app.state.control_db.work_action("press-0001") is None


async def test_the_work_chat_link_opens_the_chat_once_it_exists_else_the_work_page(
    tmp_path, monkeypatch
):
    """#3590: the receipt's link is drawn before the chat exists; it waits a little for it."""
    import httpx

    from agentdeck.web import routes_works
    from agentdeck.work_start import start_action_id

    app, _gh = _app(tmp_path, monkeypatch)
    monkeypatch.setattr(routes_works, "WORK_CHAT_POLL_S", 0.01)
    state, db = app.state.app_state, app.state.control_db
    key = "claude_code:test:sid1"
    work_id = "github_issue:eerovil/agentdeck#77"
    page = "/works/github_issue:eerovil%2Fagentdeck%2377"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # No start recorded: straight to the Work page.
        nothing = await client.get(f"{page}/chat")
        assert (nothing.status_code, nothing.headers["location"]) == (303, page)
        # Tapped while the early start is still being bound to the new Work, before its
        # start is recorded: it waits, and its chat opens once it appears.
        start_id = start_action_id(work_id)
        routes_works._EARLY_BINDING.add(work_id)

        async def appear():
            await asyncio.sleep(0.03)
            db.reserve_work_action(start_id, work_id, "new_chat")
            db.claim_start_spare(start_id, "spare-token", "chat-spare")
            routes_works._EARLY_BINDING.discard(work_id)
            await asyncio.sleep(0.03)
            state.session_tokens["spare-token"] = key

        appearing = asyncio.create_task(appear())
        found = await client.get(f"{page}/chat")
        await appearing
        assert found.status_code == 303
        assert found.headers["location"] == state.chat_path_for_session(key)
        assert found.headers["cache-control"] == "no-store"
        # The early start was refused and the usual one runs under the start id: its chat.
        state.session_tokens.pop("spare-token")
        state.session_tokens[start_id] = key
        fallback = await client.get(f"{page}/chat")
        assert fallback.headers["location"] == state.chat_path_for_session(key)
        # A refused start: the Work page, which says why.
        other = "github_issue:eerovil/agentdeck#78"
        db.reserve_work_action(start_action_id(other), other, "new_chat")
        db.settle_work_action(start_action_id(other), "failed", "at_capacity")
        refused = await client.get("/works/github_issue:eerovil%2Fagentdeck%2378/chat")
        assert refused.headers["location"] == "/works/github_issue:eerovil%2Fagentdeck%2378"


def test_an_open_form_asks_for_a_work_spare_only_where_the_deck_starts_works(
    tmp_path, monkeypatch
):
    app, _gh = _app(tmp_path, monkeypatch)
    app.state.work_router = _router()
    wanted: list[str] = []
    app.state.start_spares = SimpleNamespace(want_work=wanted.append)
    client = _client(app)

    for repository in ("eerovil/agentdeck", "eerovil/game-mod", "x/y"):
        response = client.post("/works/new/warm", data={"repository": repository})
        assert response.status_code == 204

    # Only the repository whose ownership label the router starts on; never a stranger.
    assert wanted == ["eerovil/agentdeck"]
    assert client.post(
        "/works/new/warm", data={"repository": "eerovil/agentdeck"},
        headers={"origin": "https://evil.example"},
    ).status_code == 403


@pytest.mark.parametrize(
    ("answer", "maybe", "said"),
    [
        ((1, b"", b"gh: Validation Failed (HTTP 422)\n"), False, "its agent is being stopped"),
        ((1, b"", b"HTTP 502: Bad Gateway\n"), True, "its agent was told to wait"),
    ],
    ids=["refused", "uncertain"],
)
async def test_an_early_start_whose_issue_was_not_filed_is_stopped_or_told_to_wait(
    tmp_path, monkeypatch, answer, maybe, said
):
    from agentdeck import work_start

    app, _gh = _app(tmp_path, monkeypatch, gh=_Gh(answer))
    app.state.work_router = _router()
    early = SimpleNamespace(token="early-token")
    stopped: list = []

    async def start_before_issue(*_args, **_kwargs):
        return early

    async def stop_before_issue(app_, started, why, *, maybe=False):
        stopped.append((started, why, maybe))
        return True

    monkeypatch.setattr(work_start, "start_before_issue", start_before_issue)
    monkeypatch.setattr(work_start, "stop_before_issue", stop_before_issue)

    response, _replay = await _post_and_settle(app)

    assert said in response.text
    # Its chat is linked either way: to give it the number, or to see it stop.
    assert 'href="/sessions/starting/early-token" data-new-work-chat' in response.text
    assert [(started, flag) for started, _why, flag in stopped] == [(early, maybe)]



def test_an_issue_the_shim_filed_starts_only_on_its_labels_read_back_from_github(
    tmp_path, monkeypatch
):
    """#3371 review: the caller names the issue; GitHub, not the caller, says its labels."""
    from datetime import UTC, datetime, timedelta

    app, _gh = _app(tmp_path, monkeypatch)
    filed: list = []
    app.state.work_router = SimpleNamespace(
        switched=lambda repository: repository == "eerovil/agentdeck",
        # As the real router: only the start label starts anything.
        note_filed=lambda *args, assignee="": "agent" in args[2]
        and (filed.append((*args, assignee)) or True),
    )
    now = datetime.now(UTC)
    records = {
        78: {
            "state": "OPEN",
            "is_pr": False,
            "labels": ["agent"],
            "updatedAt": now.isoformat(),
            "assignee": "Me",
        },
        79: {"state": "OPEN", "is_pr": False, "labels": [], "updatedAt": now.isoformat()},
        80: {
            "state": "OPEN",
            "is_pr": False,
            "labels": ["agent"],
            "updatedAt": (now - timedelta(days=3)).isoformat(),
        },
        81: {"state": "CLOSED", "is_pr": False, "labels": ["agent"], "updatedAt": now.isoformat()},
    }
    read: list = []

    async def refresh(refs, *, limit):
        read.extend(refs)
        return 1

    monkeypatch.setattr(app.state.issues, "refresh_issue_records", refresh)
    monkeypatch.setattr(
        app.state.issues,
        "cached_issues",
        lambda refs: {ref: records[ref[1]] for ref in refs if ref[1] in records},
    )
    client = _client(app)

    def post(issue):
        return client.post("/api/works/filed", json={"issue": issue, "labels": ["agent"]}).json()

    assert post("eerovil/agentdeck#78") == {
        "issue": "https://github.com/eerovil/agentdeck/issues/78",
        "starting": True,
    }
    # With its assignee read back, so the router starts it only where it is this deck's (#4455).
    assert filed == [("eerovil/agentdeck", 78, ["agent"], "me")]
    # Unlabelled on GitHub, old, or closed: nothing starts, whatever the caller claimed.
    for number in (79, 80, 81):
        assert post(f"eerovil/agentdeck#{number}")["starting"] is False
    assert len(filed) == 1
    # A repository the Work router does not run costs no GitHub read.
    assert post("eerovil/other#5")["starting"] is False
    assert ("eerovil/other", 5) not in read



def test_a_wait_on_an_undeclared_repositorys_pull_request_asks_whose_work_it_is(
    tmp_path, monkeypatch
):
    """#5315: the merge and commit waits the release settles go by ``runs_pull``."""
    from agentdeck import app as app_module
    from agentdeck.models import PullRequestRef

    app, _gh = _app(tmp_path, monkeypatch)
    app.state.work_router = SimpleNamespace(
        enabled=True, runs_pull=lambda repository, number: number == 4
    )
    monkeypatch.setattr(
        app_module, "work_issue_owner_of_pull", lambda *_: ("chat-a", "eerovil/agentdeck#7")
    )
    monkeypatch.setattr(
        app.state.issues,
        "cached_pulls",
        lambda refs: {ref: {"state": "OPEN", "headRefOid": "a" * 40} for ref in refs},
    )
    waits = app.state.wake_on
    for number, held in ((4, True), (3, False)):
        app.state.app_state.session_pull_requests["chat-a"] = (
            PullRequestRef("eerovil/other", number),
        )
        wait = SimpleNamespace(
            repository="eerovil/other", number=number, chat_id="chat-a",
            session_key="chat-a", sha="a" * 40,
        )  # fmt: skip
        assert waits._owns_pull(wait) is held
        assert waits._ready_head(wait) is held


def test_an_agents_ready_press_rereads_only_its_registered_open_pull_requests(
    tmp_path, monkeypatch, caplog
):
    """#3903: the shim's `gh pr ready` re-reads the row from GitHub, which wakes the Work
    router's backstop; only registered pull requests of a switched repository are read.
    #4253 review: a checklist is pressed for, to print, only for the one pull request the
    call names, registered by the calling chat; every other call only re-reads."""
    from agentdeck.models import PullRequestRef

    caplog.set_level("INFO")
    app, _gh = _app(tmp_path, monkeypatch)
    pressed: list = []
    received: list = []

    # The chat the router places each pull request with (``owner_of_pull``), by the durable
    # chat id ``chat_identity_key`` gives, which is also what the route passes on.
    placed: dict[int, str] = {}

    async def ready_press(repository, number, *, caller):
        pressed.append((repository, number))
        if number == 12:
            raise RuntimeError("services down")  # the router sends that checklist itself
        if placed.get(number) != caller:
            return {"checklist": "", "heads": []}
        return {"checklist": f"AgentDeck: before {repository}#{number}", "heads": ["abc"]}

    async def ready_received(repository, number, heads, *, caller):
        received.append((repository, number, heads, caller))
        return 1

    app.state.work_router = SimpleNamespace(
        switched=lambda repository: repository == "eerovil/agentdeck",
        # #5315: one of a declared project's Work, in a repository no project declares.
        runs_pull=lambda repository, number: (repository, number) == ("eerovil/other", 4),
        ready_press=ready_press,
        ready_received=ready_received,
    )
    state = app.state.app_state
    state.session_pull_requests["chat-a"] = (
        PullRequestRef("eerovil/agentdeck", 9),
        PullRequestRef("EEROVIL/agentdeck", 12),
        PullRequestRef("eerovil/agentdeck", 13),
        PullRequestRef("eerovil/other", 3),
        PullRequestRef("eerovil/other", 4),
    )
    # More registered open ones than one press reads: the branch picks the oldest (#3904).
    state.session_pull_requests["chat-b"] = tuple(
        PullRequestRef("eerovil/agentdeck", number) for number in (20, 21, 22, 23)
    )
    state.bind_session_token("token-a", "chat-a")
    state.bind_session_token("token-b", "chat-b")
    placed.update({9: state.chat_identity_key("chat-a"), 20: state.chat_identity_key("chat-b")})
    rows = {("eerovil/agentdeck", 13): {"state": "MERGED", "mergedAt": "x"}}
    rows[("eerovil/agentdeck", 9)] = {"state": "OPEN", "headRefName": "agent/issue-9"}
    read: list = []

    async def refresh(refs, *, limit):
        read.append(list(refs))
        return len(refs)

    monkeypatch.setattr(app.state.issues, "refresh_pull_rows", refresh)
    monkeypatch.setattr(
        app.state.issues,
        "cached_pulls",
        lambda refs: {ref: rows[ref] for ref in refs if ref in rows},
    )
    client = _client(app)

    def post(path="/api/works/pr-ready", **body):
        return client.post(path, json=body).json()

    answer = post(repository="EEROVIL/agentdeck", number=9, session_token="token-a")
    # Even during a rolling upgrade the ready command receives no checklist.
    assert answer["checklist"] == "" and "heads" not in answer
    assert answer["refreshed"] == 1
    assert read == [[("eerovil/agentdeck", 9)]]
    assert pressed == [("eerovil/agentdeck", 9)]
    assert post(repository="eerovil/agentdeck", number=12, session_token="token-a")[
        "checklist"
    ] == ""
    # The current branch's (no number): the one whose cached row has that branch, though
    # four newer ones are registered too.
    answer = post(repository="eerovil/agentdeck", branch="agent/issue-9", session_token="token-a")
    assert answer["refreshed"] == 1 and answer["checklist"] == ""
    assert read[-1] == [("eerovil/agentdeck", 9)]
    # Another chat's pull request, even one both chats registered: re-read, but the router
    # hands its checklist only to the chat it places it with (#4253 review).
    state.session_pull_requests["chat-b"] += (PullRequestRef("eerovil/agentdeck", 9),)
    answer = post(repository="eerovil/agentdeck", number=9, session_token="token-b")
    assert answer["refreshed"] == 1 and answer["checklist"] == "" and "heads" not in answer
    answer = post(repository="eerovil/agentdeck", number=20, session_token="token-a")
    assert answer["refreshed"] == 1 and answer["checklist"] == ""
    # No token, or an unknown one: re-read, not pressed for.
    pressed.clear()
    assert post(repository="eerovil/agentdeck", number=9)["checklist"] == "" and pressed == []
    assert post(repository="eerovil/agentdeck", number=9, session_token="nope")["checklist"] == ""
    # No cached row names the branch, with two chats' pull requests open: the open registered
    # ones are re-read, at most four, and none is pressed for, so no chat's checklist lands
    # in another's reply.
    answer = post(repository="eerovil/agentdeck", branch="unknown", session_token="token-b")
    assert len(read[-1]) == 4 and ("eerovil/agentdeck", 13) not in read[-1]
    assert answer["checklist"] == "" and pressed == []
    # Not registered, or not a switched repository: no GitHub read.
    assert post(repository="eerovil/agentdeck", number=99)["refreshed"] == 0
    assert post(repository="eerovil/other", number=3)["refreshed"] == 0
    assert len(read) == 8
    assert ("eerovil/agentdeck", 99) not in pressed and ("eerovil/other", 3) not in pressed
    placed[4] = placed[9]
    answer = post(repository="eerovil/other", number=4, session_token="token-a")
    assert answer["refreshed"] == 1 and answer["checklist"] == ""
    # Both of that repository's at once: the one left out is named in the log (#5316 review).
    caplog.clear()
    assert post(repository="eerovil/other", session_token="token-a")["refreshed"] == 1
    assert read[-1] == [("eerovil/other", 4)]
    assert "eerovil/other#3 left alone" in caplog.text and "other#4 left" not in caplog.text

    # The printed word names the heads, and the router matches them and the caller's chat
    # against the pending message; no token, or no heads, asks it nothing.
    received_path = "/api/works/pr-ready/received"
    assert post(
        received_path,
        repository="EEROVIL/agentdeck",
        number=9,
        heads=["abc"],
        session_token="token-a",
    )["taken"] == 1
    assert post(received_path, repository="eerovil/agentdeck", number=9, heads=["abc"])[
        "taken"
    ] == 0
    assert post(received_path, repository="eerovil/agentdeck", number=9, session_token="token-a")[
        "taken"
    ] == 0
    assert received == [("eerovil/agentdeck", 9, ["abc"], placed[9])]


def test_unticking_spec_only_leaves_its_label_off(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)

    _file(_client(app), spec_only=False)

    (call,) = _creates(gh)
    assert _labels(call) == ["agent"]


def test_a_project_without_a_spec_only_label_ignores_the_box(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)

    _file(_client(app), repository="eerovil/game-mod")

    (call,) = _creates(gh)
    assert _labels(call) == ["claude"] and call[2] == "eerovil/game-mod"


def test_the_repository_is_matched_without_regard_to_case(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)

    _file(_client(app), repository="northwind/store")

    ((argv, _stdin, repo),) = _creates(gh)
    assert argv[4] == "repos/Northwind/store/issues"
    assert repo == "Northwind/store"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"repository": "eerovil/unknown"}, "choose a repository"),
        ({"message": "   "}, "write what the Work is about"),
        ({"message": "###\n- \n"}, "write what the Work is about"),
        # GitHub's issue-body limit, not the deck's (#2677): no message cap by default.
        ({"message": "x" * 60_001}, "longer than 60000"),
        ({"action_id": "bad id!"}, "no usable action ID"),
    ],
    ids=["unknown-repo", "blank", "punctuation-only", "too-long", "bad-action-id"],
)
def test_a_request_that_cannot_be_filed_is_refused_before_anything_is_written(
    tmp_path, monkeypatch, fields, reason
):
    app, gh = _app(tmp_path, monkeypatch)

    response = _file(_client(app), **fields)

    assert response.status_code == 422 and reason in response.text
    assert 'data-new-work-receipt="refused"' in response.text
    assert gh.calls == []


@pytest.mark.parametrize(
    "headers",
    [{"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}],
    ids=["origin", "fetch-site"],
)
def test_a_cross_site_filing_is_refused(tmp_path, monkeypatch, headers):
    app, gh = _app(tmp_path, monkeypatch)

    response = _file(_client(app), **headers)

    assert response.status_code == 403 and gh.calls == []


def test_a_replayed_press_answers_with_what_it_did_and_files_once(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    client = _client(app)

    first = _file(client)
    again = _file(client)

    assert first.status_code == again.status_code == 200
    assert "Already filed" in again.text
    assert "https://github.com/eerovil/agentdeck/issues/77" in again.text
    assert len(_creates(gh)) == 1


def test_an_action_id_reused_for_another_repository_is_refused(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    client = _client(app)
    _file(client)

    response = _file(client, repository="Northwind/store")

    assert response.status_code == 409 and "already used" in response.text
    assert len(_creates(gh)) == 1


def test_a_refused_authority_files_nothing_and_may_be_filed_again(tmp_path, monkeypatch):
    app, gh = _app(
        tmp_path, monkeypatch,
        gh=_Gh(gh_cli.GitHubRefusal("github: no GitHub authority configured for owner x")),
    )
    client = _client(app)

    response = _file(client)

    assert response.status_code == 409 and "no GitHub authority" in response.text
    assert "X-AgentDeck-New-Work" not in response.headers
    (press,) = app.state.control_db.load_work_actions("new-work:eerovil/agentdeck")
    assert press.state == "failed"
    # A new press is a new id, and files.
    assert _file(client, action_id="press-0002").status_code == 200


def test_a_label_github_does_not_know_is_a_definite_failure(tmp_path, monkeypatch):
    app, _gh = _app(
        tmp_path, monkeypatch,
        gh=_Gh((1, b"", b"could not add label: 'spec-only' not found\n")),
    )

    response = _file(_client(app))

    assert response.status_code == 409 and "could not add label" in response.text
    (press,) = app.state.control_db.load_work_actions("new-work:eerovil/agentdeck")
    assert press.state == "failed"


@pytest.mark.parametrize(
    "answer",
    [TimeoutError(), (1, b"", b"HTTP 502: Bad Gateway\n")],
    ids=["timeout", "server-error"],
)
def test_a_filing_with_no_answer_either_way_is_never_made_again(tmp_path, monkeypatch, answer):
    app, gh = _app(tmp_path, monkeypatch, gh=_Gh(answer))
    client = _client(app)

    response = _file(client)

    assert response.status_code == 202 and 'data-new-work-receipt="uncertain"' in response.text
    assert "May have been filed" in response.text
    assert "https://github.com/eerovil/agentdeck/issues" in response.text
    (press,) = app.state.control_db.load_work_actions("new-work:eerovil/agentdeck")
    assert press.state == "uncertain" and press.outcome is None
    replay = _file(client)
    assert replay.status_code == 202 and "may already have been filed" in replay.text
    assert len(_creates(gh)) == 1


def test_a_chat_filing_links_back_to_the_chat_and_leaves_its_issues_alone(
    tmp_path, monkeypatch
):
    app, gh = _app(tmp_path, monkeypatch)
    key = "claude_code:test:sid1"
    monkeypatch.setattr(
        "agentdeck.public_origin.public_origin", lambda **_kw: "https://deck.example"
    )

    response = _file(_client(app), query=f"?from={key}")

    assert response.status_code == 200
    ((_argv, stdin, _repo),) = _creates(gh)
    assert "Started from [this chat](https://deck.example/" in json.loads(stdin)["body"]
    # The chat belongs to another Work: the new issue is not registered on it.
    assert app.state.app_state.issues_for(key) == ()


def test_a_chat_filing_without_a_public_address_leaves_the_link_out(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    monkeypatch.setattr("agentdeck.public_origin.public_origin", lambda **_kw: "")

    _file(_client(app), query="?from=claude_code:main:unknown")

    ((_argv, stdin, _repo),) = _creates(gh)
    assert "Started from" not in json.loads(stdin)["body"]


# --- attachments ----------------------------------------------------------------------------------

def test_attachments_stay_on_the_deck_and_the_issue_only_names_them(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    files = [
        ("images", ("image.png", PNG, "image/png")),
        ("images", ("image.png", PNG, "image/png")),
        ("images", ("notes?.txt", b"hello", "text/plain")),
    ]

    response = _file(_client(app), files=files)

    assert response.status_code == 200
    # One write to GitHub, the issue: no file travels there.
    ((_argv, stdin, _repo),) = gh.calls
    assert _creates(gh) == gh.calls
    body = json.loads(stdin)["body"]
    folder = new_work.FILES_ROOT / "eerovil/agentdeck/press-0001"
    assert (folder / "image.png").read_bytes() == PNG
    assert (folder / "image-2.png").read_bytes() == PNG
    assert (folder / "notes?.txt").read_bytes() == b"hello"
    assert stat.S_IMODE(new_work.FILES_ROOT.stat().st_mode) == 0o700
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / "image.png").stat().st_mode) == 0o600
    for name in ("image.png", "image-2.png", "notes?.txt"):
        assert f"`{folder / name}`" in body
    assert "github.com" not in body and base64.b64encode(PNG).decode() not in body


def test_each_press_has_its_own_folder_and_a_replay_saves_nothing_more(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    client = _client(app)
    shot = [("images", ("shot.png", PNG, "image/png"))]

    _file(client, action_id="press-0001", files=shot)
    _file(client, action_id="press-0002", files=[("images", ("shot.png", b"other", "text/plain"))])
    replay = _file(client, action_id="press-0001", files=[("images", ("x.png", PNG, "image/png"))])

    assert "Already filed" in replay.text and len(_creates(gh)) == 2
    root = new_work.FILES_ROOT / "eerovil/agentdeck"
    assert (root / "press-0001/shot.png").read_bytes() == PNG
    assert (root / "press-0002/shot.png").read_bytes() == b"other"
    assert not (root / "press-0001/x.png").exists()


def test_the_early_agent_gets_the_same_paths_the_issue_has(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    target = new_work.Target("eerovil/agentdeck", "agentdeck", "agent")
    told: list[str] = []

    outcome = asyncio.run(
        new_work.file(
            target,
            title="T",
            text="T",
            spec_only=False,
            folder="press-0001",
            attachments=[new_work.Attachment("a.png", PNG)],
            on_body=told.append,
        )
    )

    assert outcome.state == "done"
    assert str(new_work.FILES_ROOT / "eerovil/agentdeck/press-0001/a.png") in told[0]
    ((_argv, stdin, _repo),) = gh.calls
    assert json.loads(stdin)["body"] == told[0]


def test_a_project_with_no_evidence_repository_takes_files(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)

    response = _file(
        _client(app),
        repository="eerovil/game-mod",
        files=[("images", ("shot.png", PNG, "image/png"))],
    )

    assert response.status_code == 200
    assert (new_work.FILES_ROOT / "eerovil/game-mod/press-0001/shot.png").is_file()


def test_a_failed_save_files_nothing_and_says_which_file(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    files = [
        ("images", ("first.png", PNG, "image/png")),
        ("images", ("shot.png", PNG, "image/png")),
    ]
    real_open = os.open

    def full_disk(path, *args, **kwargs):
        if str(path).endswith("shot.png"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(new_work.os, "open", full_disk)

    response = _file(_client(app), files=files)

    assert response.status_code == 409
    assert "shot.png could not be kept: No space left on device" in response.text
    assert gh.calls == []
    assert not (new_work.FILES_ROOT / "eerovil/agentdeck/press-0001").exists()
    (press,) = app.state.control_db.load_work_actions("new-work:eerovil/agentdeck")
    assert press.state == "failed"


def test_a_filing_github_refused_removes_its_files(tmp_path, monkeypatch):
    app, _gh = _app(tmp_path, monkeypatch, gh=_Gh((1, b"", b"HTTP 422: Invalid request\n")))

    response = _file(_client(app), files=[("images", ("shot.png", PNG, "image/png"))])

    assert response.status_code == 409
    assert not (new_work.FILES_ROOT / "eerovil/agentdeck/press-0001").exists()


def test_an_uncertain_filing_keeps_its_files(tmp_path, monkeypatch):
    app, _gh = _app(tmp_path, monkeypatch, gh=_Gh(TimeoutError()))

    response = _file(_client(app), files=[("images", ("shot.png", PNG, "image/png"))])

    assert response.status_code == 202
    assert (new_work.FILES_ROOT / "eerovil/agentdeck/press-0001/shot.png").is_file()


def test_the_sweep_removes_only_old_press_folders(tmp_path, monkeypatch):
    root = tmp_path / "files"
    monkeypatch.setattr(new_work, "FILES_ROOT", root)
    old, fresh = root / "o/r/old-press", root / "o/r/new-press"
    for folder in (old, fresh):
        folder.mkdir(parents=True)
        (folder / "a.png").write_bytes(PNG)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "o/r/link").symlink_to(outside)
    now = time.time()
    os.utime(old, (now - new_work.FILES_TTL_S - 60,) * 2)
    os.utime(outside, (now - new_work.FILES_TTL_S - 60,) * 2)

    new_work.sweep_old_files(now)

    assert not old.exists() and (fresh / "a.png").exists()
    assert outside.is_dir() and (root / "o/r/link").is_symlink()


def test_too_many_files_are_refused_before_any_upload(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)
    files = [("images", (f"f{index}.txt", b"x", "text/plain")) for index in range(5)]

    response = _file(_client(app), files=files)

    assert response.status_code == 422 and gh.calls == []


# --- the form on the pages ------------------------------------------------------------------------

def test_the_front_page_offers_a_closed_new_work_form(tmp_path, monkeypatch):
    app, _gh = _app(tmp_path, monkeypatch)

    page = _client(app).get("/")

    assert page.status_code == 200
    assert '<details class="new-chat new-work" id="new-work">' in page.text
    # At the page's end, after every group, and the page's only one: in the pinned project
    # line it crowded the tabs (#5324).
    assert page.text.index('id="new-work"') > page.text.index('id="front-starred"')
    assert page.text.count('id="new-work"') == 1
    assert "<summary>＋ New work</summary>" in page.text
    assert 'data-agentdeck-action="new_work"' in page.text
    assert 'value="eerovil/agentdeck"' in page.text
    assert "the issue lists only their links and paths. Don't attach secrets." in page.text
    # #4181: no Work here is started by the deck, so there is nothing to pick.
    assert "new-work-advanced" not in page.text
    # Account, model and effort, collapsed; only accounts its Work may run on, and only for
    # a repository whose Work the deck starts (not Northwind/store, a Poller's).
    _startable(app, monkeypatch)
    page = _client(app).get("/")
    assert (
        '<details class="advanced-settings new-work-advanced" data-new-work-advanced'
        ' data-repositories="eerovil/agentdeck" data-auto-provider="claude_code">' in page.text
    )
    assert '<option value="">Auto (most usage left)</option>' in page.text
    assert (
        '<option value="claude_code:test" data-provider="claude_code"'
        ' data-repositories="eerovil/agentdeck">' in page.text
    )
    assert (
        '<option value="codex:cx" data-provider="codex" data-repositories="eerovil/agentdeck">'
        in page.text
    )
    # Each provider's models and efforts; the script keeps the chosen account's, and Auto
    # is Claude, so Codex's start hidden.
    assert '<option value="opus" data-provider="claude_code">Opus</option>' in page.text
    assert '<option value="high" data-provider="claude_code">High</option>' in page.text
    assert (
        '<option value="gpt-6-sol" data-provider="codex" hidden disabled>GPT-6 Sol</option>'
        in page.text
    )
    # It guesses its project from what is typed (#3367); a chat's own form does not.
    assert "data-guess-project" in page.text
    assert "data-guess-project" not in _client(app).get("/sessions/claude_code:test:sid1").text


async def test_haiku_picks_a_new_works_project_only_from_the_offered_ones(tmp_path, monkeypatch):
    from agentdeck import guess_cli

    app, _gh = _app(tmp_path, monkeypatch)
    replies = ["northwind/STORE", "eerovil/somewhere-else"]
    prompts: list[str] = []

    async def runner(account, prompt):
        prompts.append(prompt)
        return replies.pop(0)

    monkeypatch.setattr(guess_cli, "run_claude", runner)
    text = "The checkout page shows the wrong shipping price for Finland"
    client = _client(app)

    def ask(words):
        return client.post("/works/new/guess-project", data={"text": words}).json()

    assert ask(text) == {"repository": "Northwind/store"}
    assert "- eerovil/agentdeck (agentdeck)" in prompts[0] and text in prompts[0]
    # An answer the form does not offer moves nothing.
    assert ask(text) == {"repository": ""}
    # Too little typed, a secret (#4610), or guessing switched off: no call at all.
    assert ask("/secret TOKEN a-value-long-enough-to-be-guessed-from") == {"repository": ""}
    assert ask("fix it") == {"repository": ""}
    app.state.db.record_guessing_enabled(False)
    assert ask(text) == {"repository": ""}
    assert len(prompts) == 2
    assert "data-guess-project" not in client.get("/").text


def test_no_form_without_a_poller_repository(tmp_path, monkeypatch):
    app, _gh = _app(tmp_path, monkeypatch, board=BoardView())

    page = _client(app).get("/")

    assert 'class="new-chat new-work"' not in page.text


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_front_page_form_files_keeps_words_on_failure_and_follows_the_project(
    tmp_path, monkeypatch
):
    """Closed by default, attaching works on every project, and only "Filed" clears it."""
    import os

    from conftest import async_playwright
    from test_web import _live_server

    gh = _Gh(
        gh_cli.GitHubRefusal("github: no GitHub authority configured for owner eerovil"),
    )
    app, gh = _app(tmp_path, monkeypatch, gh=gh)
    await app.state.work_overview.refresh()
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        box = page.locator("details#new-work")
        summary = box.locator("summary")
        await summary.wait_for()
        # Shut, it is one line: the page is no taller than its summary.
        assert await box.get_attribute("open") is None
        closed = await box.evaluate("el => el.getBoundingClientRect().height")
        assert closed <= await summary.evaluate("el => el.getBoundingClientRect().height") + 3

        await summary.click()
        form = box.locator("form")
        message = form.locator('textarea[name="message"]')
        repository = form.locator('select[name="repository"]')
        attach = form.locator(".new-work-attach")
        assert await repository.input_value() == "eerovil/agentdeck"
        await repository.select_option("eerovil/agentdeck")
        assert await attach.is_visible()
        await form.locator('input[name="images"]').set_input_files(
            {"name": "shot.png", "mimeType": "image/png", "buffer": PNG}
        )
        await form.locator(".paste-preview").wait_for()
        # Files stay on the deck, so every project takes them and a picked file stays.
        await repository.select_option("eerovil/game-mod")
        assert await attach.is_visible()
        assert await form.locator(".paste-preview").count() == 1
        assert await form.locator("[data-new-work-spec-only]").is_hidden()
        await repository.select_option("eerovil/agentdeck")
        await message.fill("Usage chart labels overlap on phone")

        # A refusal answers in words and keeps what was typed.
        await form.locator('button[type="submit"]').click()
        result = box.locator("[data-new-work-result]")
        await result.locator('[data-new-work-receipt="refused"]').wait_for()
        assert "no GitHub authority" in await result.inner_text()
        assert await message.input_value() == "Usage chart labels overlap on phone"

        # No answer at all may still have filed: say so, keep the words.
        await page.route("**/works/new", lambda route: route.abort())
        await form.locator('button[type="submit"]').click()
        await result.locator('[data-new-work-receipt="uncertain"]').wait_for()
        assert "may have been filed" in await result.inner_text()
        assert await message.input_value() == "Usage chart labels overlap on phone"
        await page.unroute("**/works/new")

        # Filed: the link, a cleared form, and this repository remembered for next time.
        await form.locator('button[type="submit"]').click()
        await result.locator('[data-new-work-receipt="sent"]').wait_for()
        assert "Filed eerovil/agentdeck#77" in await result.inner_text()
        assert await message.input_value() == ""
        assert await page.evaluate(
            "() => localStorage.getItem('agentdeck:new-work:last-repository')"
        ) == "eerovil/agentdeck"
        if shots:
            await box.screenshot(path=os.path.join(shots, "new-work-front-filed.png"))
        assert len(_creates(gh)) == 2

        await page.reload()
        await page.locator("details#new-work summary").click()
        assert await page.locator(
            'details#new-work select[name="repository"]'
        ).input_value() == "eerovil/agentdeck"

        # The project is guessed from the words (#3367): a project named in them, for
        # free, else Haiku's pick once typing pauses; never over a project picked by hand.
        select = page.locator('details#new-work select[name="repository"]')
        message = page.locator('details#new-work textarea[name="message"]')
        guessed_note = page.locator("details#new-work [data-new-work-guessed]")
        # A bare repository name is a common word ("issues"), so it decides nothing.
        await message.fill("Tidy the issues")
        await page.wait_for_timeout(1300)
        assert await select.input_value() == "eerovil/agentdeck"
        assert await guessed_note.is_hidden()
        await message.fill("The Minecraft server forgets the world on restart")
        await page.wait_for_function(
            "document.querySelector('details#new-work select').value"
            " === 'eerovil/game-mod'"
        )
        assert await guessed_note.is_visible()
        asked = []

        async def haiku(route):
            asked.append(route.request.post_data)
            await route.fulfill(json={"repository": "Northwind/store"})

        await page.route("**/works/new/guess-project", haiku)
        await message.fill("The checkout shows the wrong shipping price for Finland")
        await page.wait_for_function(
            "document.querySelector('details#new-work select').value"
            " === 'Northwind/store'"
        )
        assert len(asked) == 1
        await select.select_option("eerovil/agentdeck")
        assert await guessed_note.is_hidden()
        await message.fill("Minecraft too: the checkout shows the wrong price")
        await page.wait_for_timeout(1300)
        assert await select.input_value() == "eerovil/agentdeck"
        assert len(asked) == 1
        await page.unroute("**/works/new/guess-project")
        await message.fill("")

        # "Guess for me" switched off: a named project moves nothing (#3367).
        app.state.db.record_guessing_enabled(False)
        await page.reload()
        await page.locator("details#new-work summary").click()
        assert await select.input_value() == "eerovil/agentdeck"
        await message.fill("The Minecraft server forgets the world on restart")
        await page.wait_for_timeout(1300)
        assert await select.input_value() == "eerovil/agentdeck"
        assert await guessed_note.is_hidden()
        await message.fill("")
        app.state.db.record_guessing_enabled(True)
        await page.reload()
        await page.locator("details#new-work summary").click()

        # A list filtered to one project files there (#3253); a pick already in
        # that project stays.
        await page.evaluate("""() => {
          const main = document.querySelector('.front-page main');
          for (const name of ['trailhead', 'minecraft']) {
            const row = document.createElement('article');
            row.setAttribute('data-work-project', name);
            main.appendChild(row);
          }
          window.AgentDeckFront.apply();
        }""")
        select = page.locator('details#new-work select[name="repository"]')
        await page.locator('[data-project-tab="trailhead"]').click()
        # Its tracker, though docker sorts first (#3882).
        assert await select.input_value() == "Northwind/issues"
        if shots:
            await page.screenshot(path=os.path.join(shots, "new-work-follows-filter.png"))
        await select.select_option("Northwind/store")
        await page.locator("details#new-work summary").click()
        await page.locator("details#new-work summary").click()
        assert await select.input_value() == "Northwind/store"
        await page.locator('[data-project-tab="minecraft"]').click()
        assert await select.input_value() == "eerovil/game-mod"
        assert await page.locator("details#new-work .new-work-attach").is_visible()

        # A project that sorts first starts on its docker only as the browser's automatic
        # first option, which is no one's choice: its tab and its name still land on the
        # tracker (#3882 review).
        later = dataclasses.replace(MINECRAFT, issue_repositories=("zeta/game-mod",))
        monkeypatch.setattr(
            app.state.issues, "read_board", lambda: BoardView(scopes=(TRAILHEAD, later))
        )
        fresh = await browser.new_page(viewport={"width": 390, "height": 844},
                                       service_workers="block")
        await fresh.goto(base + "/")
        await fresh.locator("details#new-work summary").click()
        select = fresh.locator('details#new-work select[name="repository"]')
        assert await select.input_value() == "Northwind/docker"
        await fresh.locator('details#new-work textarea[name="message"]').fill(
            "Trailhead: the checkout shows the wrong price"
        )
        await fresh.wait_for_function(
            "document.querySelector('details#new-work select').value === 'Northwind/issues'"
        )
        await fresh.reload()
        await fresh.evaluate("""() => {
          const main = document.querySelector('.front-page main');
          for (const name of ['trailhead', 'minecraft']) {
            const row = document.createElement('article');
            row.setAttribute('data-work-project', name);
            main.appendChild(row);
          }
          window.AgentDeckFront.apply();
        }""")
        await fresh.locator('[data-project-tab="trailhead"]').click()
        await fresh.locator("details#new-work summary").click()
        assert await select.input_value() == "Northwind/issues"
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_edit_advanced_hides_and_clears_its_picks_for_a_poller_repository(
    tmp_path, monkeypatch
):
    """#4181 review: in a form listing a deck-started and a Poller-started repository,
    moving to the Poller's hides the whole box and sends none of its picks."""
    from conftest import async_playwright
    from test_web import _live_server

    app, _gh = _app(tmp_path, monkeypatch)
    _startable(app, monkeypatch)
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        await page.locator("details#new-work > summary").click()
        form = page.locator("details#new-work form")
        box = form.locator("[data-new-work-advanced]")
        await form.locator('select[name="repository"]').select_option("eerovil/agentdeck")
        assert await box.is_visible()
        await box.locator("summary").click()
        await form.locator('select[name="account_key"]').select_option("claude_code:test")
        await form.locator('select[name="model"]').select_option("opus")
        await form.locator('select[name="effort"]').select_option("high")
        summary = form.locator("[data-new-work-advanced-summary]")
        assert await summary.text_content() == "test · Opus · High effort"
        # A Codex account offers Codex's models only; Claude's pick goes back to Default,
        # and an effort both offer stays.
        models = form.locator('select[name="model"]')
        await form.locator('select[name="account_key"]').select_option("codex:cx")
        offered = await models.evaluate("s => Array.from(s.options).map(o => o.value)")
        assert "opus" not in offered and "gpt-6-sol" in offered
        assert await summary.text_content() == "cx · default model · High effort"
        await models.select_option("gpt-6-sol")
        await form.locator('select[name="effort"]').select_option("ultra")
        # Back on Auto (a Claude account), Codex's picks are gone again.
        await form.locator('select[name="account_key"]').select_option("")
        offered = await models.evaluate("s => Array.from(s.options).map(o => o.value)")
        assert "opus" in offered and "gpt-6-sol" not in offered
        assert await summary.text_content() == "Auto account · default model"
        await form.locator('select[name="account_key"]').select_option("claude_code:test")
        await models.select_option("opus")
        await form.locator('select[name="effort"]').select_option("high")

        await form.locator('select[name="repository"]').select_option("Northwind/store")
        assert not await box.is_visible()
        sent = await form.evaluate(
            "f => ['account_key', 'model', 'effort'].filter(n => new FormData(f).get(n))"
        )
        assert sent == []

        # Back on a deck-started repository the box returns with nothing picked.
        await form.locator('select[name="repository"]').select_option("eerovil/agentdeck")
        assert await box.is_visible()
        assert await summary.text_content() == "Auto account · default model"
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["front", "chat"])
async def test_a_filing_puts_account_model_and_effort_back_on_their_defaults(
    tmp_path, monkeypatch, where
):
    """#5717: a pick is for one Work. Only a filing known to have landed resets it."""
    import os

    from conftest import async_playwright
    from test_web import _live_server

    gh = _Gh(
        gh_cli.GitHubRefusal("github: no GitHub authority configured for owner eerovil"),
    )
    app, gh = _app(tmp_path, monkeypatch, gh=gh)
    _startable(app, monkeypatch)
    key = "claude_code:test:sid1"
    app.state.app_state.add_issue(key, IssueRef("eerovil/agentdeck", 2400))
    path, box_id = ("/", "new-work") if where == "front" else (
        f"/sessions/{key}", "session-new-work")
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    names = ("account_key", "model", "effort")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + path)
        box = page.locator(f"details#{box_id}")
        await box.locator("> summary").click()
        form = box.locator("form")
        advanced = form.locator("[data-new-work-advanced]")
        await form.locator('select[name="repository"]').select_option("eerovil/agentdeck")
        await advanced.locator("summary").click()
        line = form.locator("[data-new-work-advanced-summary]")
        submit = form.locator('button[type="submit"]')
        message = form.locator('textarea[name="message"]')

        async def pick(*values):
            for name, value in zip(names, values, strict=True):
                await form.locator(f'select[name="{name}"]').select_option(value)

        async def picked():
            return tuple([
                await form.locator(f'select[name="{name}"]').input_value() for name in names
            ])

        async def offered(name):
            return await form.locator(f'select[name="{name}"]').evaluate(
                "s => Array.from(s.options).map(o => o.value)")

        async def receipt(state):
            await box.locator(f'[data-new-work-receipt="{state}"]').wait_for()

        codex = ("codex:cx", "gpt-6-sol", "ultra")
        claude_lists = await offered("model"), await offered("effort")
        await pick(*codex)
        codex_line = await line.text_content()
        await message.fill("Usage chart labels overlap on phone")
        # Refused, then no answer at all: the picks stay, as the words do.
        await submit.click()
        await receipt("refused")
        assert await picked() == codex
        await page.route("**/works/new*", lambda route: route.abort())
        await submit.click()
        await receipt("uncertain")
        assert await picked() == codex
        assert await line.text_content() == codex_line
        await page.unroute("**/works/new*")
        # An answer saying it may have been filed keeps them too.
        await page.route("**/works/new*", lambda route: route.fulfill(
            status=200, content_type="text/html",
            body='<p data-new-work-receipt="uncertain" id="maybe">May have been filed</p>'))
        await submit.click()
        await box.locator("#maybe").wait_for()
        assert await picked() == codex
        await page.unroute("**/works/new*")
        if shots:
            await box.screenshot(path=os.path.join(shots, f"{where}-picked.png"))

        sent = []
        page.on("request", lambda request: sent.append(request.post_data_buffer or b"")
                if "/works/new" in request.url and "/works/new/" not in request.url else None)

        def field(body, name):
            found = body.split(f'name="{name}"\r\n\r\n'.encode(), 1)
            return found[1].split(b"\r\n", 1)[0].decode() if len(found) == 2 else ""

        # Filed on what was picked; then every pick is a default again, lists included.
        await submit.click()
        await receipt("sent")
        assert tuple(field(sent[-1], name) for name in names) == codex
        assert await picked() == ("", "", "")
        assert (await offered("model"), await offered("effort")) == claude_lists
        assert await line.text_content() == "Auto account · default model"
        if shots:
            await box.screenshot(path=os.path.join(shots, f"{where}-filed.png"))

        # So the next Work, with nothing picked, is sent with no pick; and a Claude
        # account's pick goes the same way.
        for values in (("", "", ""), ("claude_code:test", "opus", "high")):
            await pick(*values)
            await message.fill("Another one")
            before = len(sent)
            await submit.click()
            await page.wait_for_function(
                "id => !document.querySelector(`#${id} textarea[name=message]`).value", arg=box_id)
            assert len(sent) == before + 1
            assert tuple(field(sent[-1], name) for name in names) == values
            assert await picked() == ("", "", "")
            assert await line.text_content() == "Auto account · default model"
        await browser.close()


def test_the_chat_page_offers_new_work_from_this_chat_on_its_issues_repository(
    tmp_path, monkeypatch
):
    app, _gh = _app(tmp_path, monkeypatch)
    key = "claude_code:test:sid1"
    app.state.app_state.add_issue(key, IssueRef("Northwind/store", 9))

    page = _client(app).get(f"/sessions/{key}")

    assert page.status_code == 200
    controls = page.text.split('<div class="detail-controls">', 1)[1]
    box = controls.split('<details class="new-chat new-work" id="session-new-work">', 1)[1]
    box = box.split("</details>", 1)[0]
    assert "New work from this chat" in box
    assert 'hx-post="/works/new?from=claude_code%3Atest%3Asid1"' in box
    assert 'data-new-work-default="Northwind/store"' in box
    assert 'value="Northwind/store" data-project="trailhead"' in box


@pytest.mark.browser
@pytest.mark.asyncio
async def test_the_chat_page_control_is_one_chip_until_opened(tmp_path, monkeypatch):
    import os

    from conftest import async_playwright
    from test_web import _live_server

    app, gh = _app(tmp_path, monkeypatch)
    key = "claude_code:test:sid1"
    app.state.app_state.add_issue(key, IssueRef("eerovil/agentdeck", 2400))
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + f"/sessions/{key}")
        box = page.locator("details#session-new-work")
        await box.locator("summary").wait_for()
        # Closed, it is no taller than the other controls in its row.
        others = await page.locator(
            ".detail-controls > :not(#session-new-work)"
        ).evaluate_all(
            "els => els.map(el => el.getBoundingClientRect().height)"
        )
        mine = await box.evaluate("el => el.getBoundingClientRect().height")
        assert mine <= max(others) + 4
        if shots:
            await page.locator(".detail-controls").screenshot(
                path=os.path.join(shots, "new-work-chat-closed.png")
            )

        await box.locator("summary").click()
        form = box.locator("form")
        assert await form.locator('select[name="repository"]').input_value() == (
            "eerovil/agentdeck"
        )
        await form.locator('textarea[name="message"]').fill(
            "Webhook tailer re-reads the whole stream after restart"
        )
        await form.locator('button[type="submit"]').click()
        await box.locator('[data-new-work-receipt="sent"]').wait_for()
        if shots:
            await box.screenshot(path=os.path.join(shots, "new-work-chat-filed.png"))
        ((_argv, stdin, _repo),) = _creates(gh)
        assert json.loads(stdin)["body"].startswith(
            "Webhook tailer re-reads the whole stream after restart"
        )
        await browser.close()
