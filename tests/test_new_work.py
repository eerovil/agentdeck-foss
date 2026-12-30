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
import re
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


def test_a_long_picker_keeps_only_its_most_used_repositories():
    many = [new_work.Target(f"Acme/R{n}", "acme", "agent") for n in range(10)]
    everything = {item.repository for item in many}
    counts = {f"acme/r{n}": n for n in range(10)} | {"acme/gone": 99}

    # The eight most used, whatever their spelling; r0 had none and r1 the fewest.
    assert new_work.short_list(many, counts) == everything - {"Acme/R0", "Acme/R1"}
    assert new_work.short_list(many, {"acme/r3": 1}) == {"Acme/R3"}
    # Nothing to go by, or already short: every one.
    assert new_work.short_list(many, {}) == everything
    assert new_work.short_list(many[:8], {"acme/r3": 1}) == {f"Acme/R{n}" for n in range(8)}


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
          files=None, query="", draft_only=False, **headers):
    data = {"message": message, "repository": repository, "client_action_id": action_id}
    if spec_only:
        data["spec_only"] = "1"
    if draft_only:
        data["draft_only"] = "1"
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
    # No Work router starts it here, and no chat link is offered.
    assert "Poller" not in response.text  # no Poller starts Works now (#5822)
    assert "only where the Work Controller manages its repository" in response.text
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
        # The hidden marker a retry finds the issue by (#5868).
        "body": "Chart labels overlap on phone\n\nUnder 400px.\n\n"
        "<!-- agentdeck-new-work press-0001 -->\n",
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


@pytest.mark.parametrize(
    "pick",
    [{"account_key": "claude_code:test"}, {"model": "opus"}, {"effort": "high"}],
)
def test_a_pick_files_nothing_where_this_deck_starts_no_work(tmp_path, monkeypatch, pick):
    """#5829: nothing there reads the pick, so it is refused, not dropped."""
    app, gh = _app(tmp_path, monkeypatch)
    client = _client(app)
    data = {
        "message": "Chart labels overlap",
        "repository": "eerovil/agentdeck",
        "client_action_id": "press-0001",
        **pick,
    }

    response = client.post("/works/new", data=data)

    assert response.status_code == 422 and "would be dropped" in response.text
    assert gh.calls == []
    assert app.state.control_db.work_action("press-0001") is None


def test_unticking_spec_only_leaves_its_label_off(tmp_path, monkeypatch):
    app, gh = _app(tmp_path, monkeypatch)

    _file(_client(app), spec_only=False)

    (call,) = _creates(gh)
    assert _labels(call) == ["agent"]


@pytest.mark.parametrize("draft_only, show_first", [(False, True), (True, False), (True, True)])
def test_each_tick_adds_its_line_to_the_issue(tmp_path, monkeypatch, draft_only, show_first):
    """#6035, #6124: also in what the early agent reads, and beside Spec only."""
    app, gh = _app(tmp_path, monkeypatch)
    starts = _early(app, monkeypatch, tmp_path)
    data = {"message": "Fix it", "repository": "eerovil/agentdeck", "spec_only": "1",
            "client_action_id": "press-0001", "draft_only": str(int(draft_only)),
            "show_first": str(int(show_first))}
    assert _client(app).post("/works/new", data=data).status_code == 200
    (call,) = _creates(gh)
    body = json.loads(call[1])["body"]
    assert new_work.is_draft_only(body) is draft_only
    assert new_work.is_show_first(body) is show_first
    assert "spec-only" in _labels(call)
    ((_press, brief),) = starts
    assert new_work.is_show_first(brief) is show_first
    assert new_work.is_draft_only(brief) is draft_only and brief.startswith("Spec-only Work.")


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
    # One form per page (#6069), opened from the top bar, from above everything on the
    # page (#6041) and before the pinned project line, where it crowded the tabs (#5324),
    # and again after the list.
    text, first = page.text, 'id="chats-starred"'
    assert text.count('id="new-work"') == 1
    bar, top, bottom = [m.start() for m in re.finditer("data-new-work-open", text)]
    assert bar < text.index("</header>") < top < text.index(first)
    assert text.index(first) < text.index('id="front-bar"') < bottom
    assert bottom < text.index('id="front-board"')
    assert 'data-agentdeck-action="new_work"' in page.text
    assert 'value="eerovil/agentdeck"' in page.text
    assert "the issue lists only their links and paths. Don't attach secrets." in page.text
    # #4181: no Work here is started by the deck, so there is nothing to pick, nor once
    # chats may start.
    assert "new-work-advanced" not in page.text
    _startable(app, monkeypatch)
    assert "new-work-advanced" not in _client(app).get("/").text
    # A form with no default of its own starts on the deck's repository (#6082).
    assert 'data-new-work-home="eerovil/agentdeck"' in page.text
    assert "data-new-work-default" not in page.text
    # It guesses its project from what is typed (#3367); a chat's own form does not.
    assert "data-guess-project" in page.text
    chat = _client(app).get("/sessions/claude_code:test:sid1").text
    own = chat.split('id="session-new-work"', 1)[1].split("</form>", 1)[0]
    assert "data-guess-project" not in own
    # The top bar's form is on a chat's page too, after the chat's own forms; a chat shown as
    # a pane has no top bar, so it carries neither.
    assert chat.index('id="session-new-work"') < chat.index('id="new-work"')
    assert 'class="new-work-nav-link"' in chat
    pane = _client(app).get("/sessions/claude_code:test:sid1?pane=extra").text
    assert "data-new-work-open" not in pane and 'id="new-work"' not in pane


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


async def _clipboard_note_is_on_top(page, form):
    """📋's answer is drawn over the layer its form is in, not behind it (#6069)."""
    await page.evaluate("navigator.clipboard.read = async () => []")
    await form.locator("[data-clipboard-image]").click()
    note = page.locator(".clipboard-image-note")
    assert await note.inner_text() == "No image in the clipboard"
    # It ignores taps, which would hide it from elementFromPoint too.
    assert await note.evaluate(
        """note => {
          note.style.pointerEvents = 'auto';
          const box = note.getBoundingClientRect();
          return document.elementFromPoint(
            box.left + box.width / 2, box.top + box.height / 2) === note;
        }"""
    )


@pytest.mark.browser
@pytest.mark.asyncio
async def test_new_work_opens_over_a_chat_and_keeps_its_draft(tmp_path, monkeypatch):
    """#6069: the top bar's ＋ on a chat's page, on the narrowest phone too."""
    import os

    from conftest import async_playwright
    from test_web import _live_server
    from test_work_ui import WORK, _add

    app, _gh = _app(tmp_path, monkeypatch)
    _add(app, "claude_code:test:worker", WORK, title="Promote Work to the UI", thinking=True)
    chat = "/sessions/claude_code:test:sid1"
    work = f"/works/{WORK.repository}/{WORK.number}#page"
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(service_workers="block")
        page.set_default_timeout(8000)
        for width in (320, 341, 360, 380, 390, 430, 1100):
            await page.set_viewport_size({"width": width, "height": 800})
            for path in ("/", chat, work, "/settings"):
                await page.goto(base + path)
                bar = page.locator(".new-work-nav-link")
                assert await bar.is_visible()
                fits = await page.evaluate(
                    """() => {
                      const row = document.querySelector('.topbar-row');
                      return row.scrollWidth <= row.clientWidth
                        && document.documentElement.scrollWidth <= window.innerWidth;
                    }"""
                )
                if shots:
                    name = f"bar-{width}-{path.split('/')[1] or 'front'}.png"
                    await page.screenshot(path=os.path.join(shots, name))
                assert fits, (width, path)
                # The fullest row: the bell a phone shows, both lists lit with their numbers, the
                # Mac icon waiting, a chat's diff button, and the deploy and job pills (at the
                # live deck's widths).
                right = await page.evaluate(
                    """() => {
                      document.querySelector('.notif-bell').hidden = false;
                      document.querySelectorAll('.needs-you-menu').forEach(
                        menu => { menu.dataset.new = '1'; });
                      const diff = document.querySelector('.topbar-row .diff-toggle');
                      if (diff) diff.hidden = false;
                      for (const [link, number] of [['inbox', '12'], ['needs-you', '3']]) {
                        const count = document.createElement('span');
                        count.className = 'needs-you-count';
                        count.textContent = number;
                        document.querySelector(`.${link}-nav-link`).append(count);
                      }
                      const mac = document.createElement('a');
                      mac.className = 'mac-runner-nav-link';
                      mac.dataset.waiting = '1';
                      document.querySelector('.notif-bell').before(mac);
                      // A previous test may have warmed the deploy cache (#6145).
                      // Fill each real slot once, even if it already has a pill.
                      for (const [slot, width] of [['deployment-status', 19], ['job-queue', 27]]) {
                        const pill = document.createElement('span');
                        pill.style.cssText = `flex: none; width: ${width}px; height: 20px`;
                        document.getElementById(slot + '-slot').replaceChildren(pill);
                      }
                      return document.querySelector('#job-queue-slot > span')
                        .getBoundingClientRect().right;
                    }"""
                )
                assert right <= width, (width, path, right)
        await page.set_viewport_size({"width": 390, "height": 800})
        await page.goto(base + chat)
        opener = page.locator(".new-work-nav-link")
        dialog = page.locator("dialog#new-work")
        text = dialog.locator("textarea[name=message]")
        await opener.click()
        await page.keyboard.type("Labels overlap")  # the caret is in the form already
        if shots:
            await page.screenshot(path=os.path.join(shots, "dialog-chat.png"))
        await page.keyboard.press("Escape")
        assert await dialog.is_hidden()
        await opener.click()
        assert await text.input_value() == "Labels overlap"
        await _clipboard_note_is_on_top(page, dialog)
        if shots:
            await page.screenshot(path=os.path.join(shots, "dialog-note.png"))
        await page.mouse.click(5, 5)  # the page behind the form
        assert await dialog.is_hidden()
        # The draft is the front page's too.
        await page.goto(base + "/")
        await page.locator(".new-work-open").last.click()
        assert await text.input_value() == "Labels overlap"
        await browser.close()


def test_no_form_without_a_poller_repository(tmp_path, monkeypatch):
    app, _gh = _app(tmp_path, monkeypatch, board=BoardView())

    page = _client(app).get("/")

    assert 'class="new-chat new-work' not in page.text and "data-new-work-open" not in page.text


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
        box = page.locator("dialog#new-work")
        await page.locator(".new-work-nav-link").wait_for()
        assert await box.is_hidden()
        # The top bar's ＋, the row above the list and the one below it open the same form.
        openers = page.locator("[data-new-work-open]")
        assert await openers.count() == 3
        for index in range(3):
            await openers.nth(index).click()
            assert await box.is_visible()
            await box.locator("[data-new-work-close]").click()
            assert await box.is_hidden()
        await openers.first.click()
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
        # Draft only is the usual press, so it starts ticked and Spec only does not (#6838).
        ticks = {
            name: form.locator(f'input[name="{name}"]')
            for name in ("spec_only", "draft_only", "show_first")
        }
        usual = {"spec_only": False, "draft_only": True, "show_first": False}
        for name, tick in ticks.items():
            assert await tick.is_checked() is usual[name]
            await tick.set_checked(not usual[name])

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
        for name, tick in ticks.items():  # each was for that Work alone (#6035, #6124)
            assert await tick.is_checked() is usual[name]
        assert await page.evaluate(
            "() => localStorage.getItem('agentdeck:new-work:last-repository')"
        ) == "eerovil/agentdeck"
        if shots:
            await box.screenshot(path=os.path.join(shots, "new-work-front-filed.png"))
        assert len(_creates(gh)) == 2

        await page.reload()
        await page.locator("[data-new-work-open]").first.click()
        assert await page.locator(
            'dialog#new-work select[name="repository"]'
        ).input_value() == "eerovil/agentdeck"

        # The project is guessed from the words (#3367): a project named in them, for
        # free, else Haiku's pick once typing pauses; never over a project picked by hand.
        select = page.locator('dialog#new-work select[name="repository"]')
        message = page.locator('dialog#new-work textarea[name="message"]')
        guessed_note = page.locator("dialog#new-work [data-new-work-guessed]")
        # A bare repository name is a common word ("issues"), so it decides nothing.
        await message.fill("Tidy the issues")
        await page.wait_for_timeout(1300)
        assert await select.input_value() == "eerovil/agentdeck"
        assert await guessed_note.is_hidden()
        await message.fill("The Minecraft server forgets the world on restart")
        await page.wait_for_function(
            "document.querySelector('dialog#new-work select').value"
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
            "document.querySelector('dialog#new-work select').value"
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

        # "Guess for me" switched off: a project named in the words still decides, as it costs
        # nothing, and no model is asked (#6838).
        app.state.db.record_guessing_enabled(False)
        await page.reload()
        await page.locator("[data-new-work-open]").first.click()
        assert await select.input_value() == "eerovil/agentdeck"
        await page.route("**/works/new/guess-project", haiku)
        await message.fill("The checkout shows the wrong shipping price for Finland")
        await page.wait_for_timeout(1300)
        assert await select.input_value() == "eerovil/agentdeck" and len(asked) == 1
        await message.fill("The Minecraft server forgets the world on restart")
        await page.wait_for_function(
            "document.querySelector('dialog#new-work select').value === 'eerovil/game-mod'"
        )
        await page.unroute("**/works/new/guess-project")
        await message.fill("")
        app.state.db.record_guessing_enabled(True)
        await page.reload()
        await page.locator("[data-new-work-open]").first.click()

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
        select = page.locator('dialog#new-work select[name="repository"]')
        await page.locator("[data-new-work-close]").click()
        await page.locator('[data-project-tab="trailhead"]').click()
        await page.locator("[data-new-work-open]").first.click()
        # Its tracker, though docker sorts first (#3882).
        assert await select.input_value() == "Northwind/issues"
        if shots:
            await page.screenshot(path=os.path.join(shots, "new-work-follows-filter.png"))
        await select.select_option("Northwind/store")
        await page.locator("[data-new-work-close]").click()
        await page.locator("[data-new-work-open]").first.click()
        assert await select.input_value() == "Northwind/store"
        await page.locator("[data-new-work-close]").click()
        await page.locator('[data-project-tab="minecraft"]').click()
        await page.locator("[data-new-work-open]").first.click()
        assert await select.input_value() == "eerovil/game-mod"
        assert await page.locator("dialog#new-work .new-work-attach").is_visible()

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
        await fresh.locator("[data-new-work-open]").first.click()
        select = fresh.locator('dialog#new-work select[name="repository"]')
        assert await select.input_value() == "Northwind/docker"
        await fresh.locator('dialog#new-work textarea[name="message"]').fill(
            "Trailhead: the checkout shows the wrong price"
        )
        await fresh.wait_for_function(
            "document.querySelector('dialog#new-work select').value === 'Northwind/issues'"
        )
        # The project's own tracker, also over the repository last filed to there (#6838).
        await fresh.evaluate(
            "localStorage.setItem('agentdeck:new-work:last-repository', 'Northwind/store')"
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
        await fresh.locator("[data-new-work-open]").first.click()
        assert await select.input_value() == "Northwind/issues"
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_long_repository_list_is_folded_until_show_all(tmp_path, monkeypatch):
    """The most used show; a rule may land on a left-out one; Show all lists the rest (#6015)."""
    import os
    from datetime import UTC, datetime, timedelta

    from conftest import async_playwright
    from test_web import _live_server

    # One sorts first, so the browser picks it by itself; that alone does not list it.
    quiet = ("aaa/quiet", *(f"zeta/quiet-{n}" for n in range(1, 6)))
    board = BoardView(
        scopes=(AGENTDECK, TRAILHEAD, dataclasses.replace(MINECRAFT, issue_repositories=quiet))
    )
    app, _gh = _app(tmp_path, monkeypatch, board=board)
    db = app.state.db
    key = "claude_code:test:sid1"
    app.state.app_state.add_issue(key, IssueRef("zeta/quiet-5", 9))
    db.record_works([IssueRef("zeta/quiet-3", 1), IssueRef("zeta/quiet-5", 9)])
    db._write(
        "UPDATE works SET created_at = ?",
        ((datetime.now(UTC) - timedelta(days=40)).isoformat(),),
    )
    db.record_works([IssueRef("eerovil/agentdeck", 1), IssueRef("northwind/store", 2)])
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    listed = "els => els.map(el => el.value)"
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        page.set_default_timeout(8000)
        await page.goto(base + "/")
        box = page.locator("dialog#new-work")
        await page.locator("[data-new-work-open]").first.click()
        options = box.locator("select[name=repository] option")
        assert await options.evaluate_all(listed) == ["eerovil/agentdeck", "Northwind/store"]
        if shots:
            await box.screenshot(path=os.path.join(shots, "new-work-short-list.png"))
        # A project named in the text lands on a repository left out, which joins the list.
        await box.locator("textarea").fill("Minecraft forgets the world")
        await page.wait_for_function(
            "document.querySelector('#new-work-repository').value === 'aaa/quiet'"
        )
        assert await options.evaluate_all(listed) == [
            "aaa/quiet", "eerovil/agentdeck", "Northwind/store"
        ]
        show_all = box.locator("[data-show-all-repositories]")
        await show_all.click()
        assert await options.count() == 10
        assert await show_all.is_hidden()
        assert await box.locator("select[name=repository]").input_value() == "aaa/quiet"
        # Once filed there, the next Work starts on the deck's own repository again, and so
        # does a fresh page, whatever was filed to last (#6082).
        await box.locator('button[type="submit"]').click()
        await box.locator('[data-new-work-receipt="sent"]').wait_for()
        assert await page.evaluate(
            "() => localStorage.getItem('agentdeck:new-work:last-repository')"
        ) == "aaa/quiet"
        assert await box.locator("select[name=repository]").input_value() == "eerovil/agentdeck"
        await page.reload()
        await page.locator("[data-new-work-open]").first.click()
        assert await box.locator("select[name=repository]").input_value() == "eerovil/agentdeck"

        # A chat's own repository is offered in its form, however little used.
        await page.goto(base + f"/sessions/{key}")
        select = page.locator("#session-new-work-repository")
        assert await select.input_value() == "zeta/quiet-5"
        assert await select.locator("option").evaluate_all(listed) == [
            "eerovil/agentdeck", "Northwind/store", "zeta/quiet-5"
        ]
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_edit_advanced_picks_for_one_work_and_only_where_the_deck_starts_it(
    three_accounts, tmp_path
):
    """#4181, #6838: the box offers the repository's accounts and the chosen one's models, is
    hidden and sends nothing where this deck starts no Work, and is back on Auto once filed."""
    import os

    from conftest import async_playwright
    from test_web import _live_server

    app, _use = three_accounts
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    sent = "f => ['account_key', 'model', 'effort'].map(n => new FormData(f).get(n))"
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + "/")
        await page.locator("[data-new-work-open]").first.click()
        form = page.locator("dialog#new-work form")
        box = form.locator("[data-new-work-advanced]")
        repository = form.locator('select[name="repository"]')
        await box.locator("summary").click()
        account = box.locator("[data-new-work-account]")
        model = box.locator("[data-new-work-model]")
        assert await account.locator("option").evaluate_all("o => o.map(x => x.value)") == [
            "",
            MAIN,
            ALT,
            CODEX,
        ]
        await account.select_option(CODEX)
        assert await model.locator('option[value="opus"]').count() == 0
        await account.select_option(ALT)
        await model.select_option("opus")
        await box.locator("[data-new-work-effort]").select_option("high")
        if shots:
            await page.screenshot(path=os.path.join(shots, "new-work-picked.png"))
        await repository.select_option("Northwind/store")
        assert await box.is_hidden()
        assert await form.evaluate(sent) == [None, None, None]
        await repository.select_option("eerovil/agentdeck")
        assert await form.evaluate(sent) == ["", "", ""]
        await box.locator("summary").click()
        await account.select_option(ALT)
        await model.select_option("opus")
        await form.locator('textarea[name="message"]').fill("Fix the chart")
        await form.locator('button[type="submit"]').click()
        await page.locator('dialog#new-work [data-new-work-receipt="sent"]').wait_for()
        assert app.sent == [(ALT, "opus", None)]
        assert await form.evaluate(sent) == ["", "", ""]
        await browser.close()


@pytest.mark.parametrize("where", ["front", "chat"])
def test_a_filing_carries_no_account_model_or_effort_pick(tmp_path, monkeypatch, where):
    """Where the Work Controller manages no repository the deck starts no Work, so neither form
    offers a pick even where chats may start, and a filing goes through without one (#5932)."""
    app, gh = _app(tmp_path, monkeypatch)
    _startable(app, monkeypatch)
    key = "claude_code:test:sid1"
    app.state.app_state.add_issue(key, IssueRef("eerovil/agentdeck", 2400))
    path, box_id, query = ("/", "new-work", "") if where == "front" else (
        f"/sessions/{key}", "session-new-work", "?from=claude_code%3Atest%3Asid1")
    client = _client(app)

    page = client.get(path)

    assert page.status_code == 200
    box = page.text.split(f'id="{box_id}"', 1)[1].split("</details>", 1)[0]
    assert 'name="repository"' in box
    assert "new-work-advanced" not in page.text
    for name in ("account_key", "model", "effort"):
        assert f'name="{name}"' not in box

    response = _file(client, query=query)

    assert response.status_code == 200
    assert response.headers["X-AgentDeck-New-Work"] == "filed"
    assert len(_creates(gh)) == 1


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
        await page.click(".chat-more-open")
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
        await _clipboard_note_is_on_top(page, form)
        await form.locator('button[type="submit"]').click()
        await box.locator('[data-new-work-receipt="sent"]').wait_for()
        if shots:
            await box.screenshot(path=os.path.join(shots, "new-work-chat-filed.png"))
        ((_argv, stdin, _repo),) = _creates(gh)
        assert json.loads(stdin)["body"].startswith(
            "Webhook tailer re-reads the whole stream after restart"
        )
        await browser.close()


# --- the agent starts beside the create (#5868) ---------------------------------------------


def _early(app, monkeypatch, tmp_path, outcome=None):
    """The Work Controller runs eerovil/agentdeck with dispatch on; the early start is a fake
    that records what it got and answers ``outcome``."""
    from agentdeck.config import WorkControllerConfig, WorkControllerRepository
    from agentdeck.web import new_work_start

    repo = WorkControllerRepository(
        repository="eerovil/agentdeck", checkout=str(tmp_path / "co"), account="claude_code:test"
    )
    object.__setattr__(
        app.state.config,
        "work_controller",
        WorkControllerConfig(enabled=True, dispatch=True, repositories=[repo]),
    )
    starts: list[tuple] = []

    async def start_agent(request, repo, into, press, body, *, chosen=None, choice=None):
        starts.append((press, body))
        return dict(outcome or {"early": "started"})

    monkeypatch.setattr(new_work_start, "start_agent", start_agent)
    monkeypatch.setattr(new_work_start, "choose", lambda *_: ("claude_code:test", ""))
    return starts


def _lists(monkeypatch, *answers):
    """``gh_cli.run`` for the retry's one lookup, answering from a script."""
    calls: list[list[str]] = []

    async def run(argv, *, timeout, repo=None, owner=None):
        calls.append(list(argv))
        return answers[len(calls) - 1]

    monkeypatch.setattr(gh_cli, "run", run)
    return calls


def _start_of(app, number):
    from agentdeck.web.routes_controller import controller_store
    from agentdeck.work_controller import policy as p

    store = controller_store(SimpleNamespace(app=app))
    found = store.attempt(p.start_intent(f"github_issue:eerovil/agentdeck#{number}"))
    return found[1] if found else None


@pytest.mark.parametrize("spec_only", [False, True])
async def test_the_agent_starts_while_the_create_waits_and_becomes_the_works_start(
    tmp_path, monkeypatch, spec_only
):
    import httpx

    from agentdeck.web import new_work_start

    app, gh = _app(tmp_path, monkeypatch)
    starts = _early(app, monkeypatch, tmp_path)
    gh.gate = asyncio.Event()
    data = {
        "message": "Chart labels overlap",
        "repository": "eerovil/agentdeck",
        "client_action_id": "press-0001",
        "spec_only": str(int(spec_only)),
    }
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        pressed = asyncio.create_task(client.post("/works/new", data=data))
        for _ in range(50):
            await asyncio.sleep(0)
            if starts:
                break
        # The agent started while GitHub has not answered the create.
        assert not pressed.done() and len(_creates(gh)) == 1
        ((press, body),) = starts
        assert body.startswith("Spec-only Work.") is spec_only
        assert press == "press-0001" and "<!-- agentdeck-new-work press-0001 -->" in body
        gh.gate.set()
        response = await pressed
        await asyncio.gather(*list(new_work_start._STARTS))
        replay = await client.post("/works/new", data=data)

    assert response.status_code == 200 and "its agent is starting" in response.text
    assert response.headers["X-AgentDeck-New-Work"] == "filed"
    assert 'href="/sessions/starting/wc-new:press-0001"' in response.text
    assert "data-new-work-retry" not in response.text
    # The issue's Work starts with this agent: sent, under its token, branch and checkout.
    start = _start_of(app, 77)
    folder = new_work_start.folder_of("press-0001")
    assert (start.outcome, start.phase) == (None, "sent")
    assert start.result["token"] == "wc-new:press-0001"
    assert start.result["branch"] == f"agent/{folder}"
    assert start.result["cwd"] == str(tmp_path / "co" / ".worktrees" / folder)
    assert "Already filed" in replay.text and "issues/77" in replay.text
    assert len(_creates(gh)) == 1


def test_a_failed_create_keeps_the_agent_and_a_retry_files_it_once(tmp_path, monkeypatch):
    app, gh = _app(
        tmp_path, monkeypatch, gh=_Gh((1, b"", b"could not add label: 'x' not found\n"))
    )
    _early(app, monkeypatch, tmp_path)
    client = _client(app)

    response = _file(client, draft_only=True)

    assert response.status_code == 202 and "the issue was not filed" in response.text
    # The words are with the agent: the form is cleared, the chat linked, a retry offered.
    assert response.headers["X-AgentDeck-New-Work"] == "filed"
    assert 'href="/sessions/starting/wc-new:press-0001"' in response.text
    assert 'name="press" value="press-0001"' in response.text
    assert _start_of(app, 77) is None
    # A replay of the press offers the retry again rather than a dead end.
    assert 'value="press-0001"' in _file(client).text
    lookups = _lists(monkeypatch, (0, b"[]"))

    retried = client.post("/works/new/retry", data={"press": "press-0001"})

    assert retried.status_code == 200 and "its agent is told" in retried.text
    assert len(lookups) == 1 and "per_page=50" in lookups[0][2]
    (_first, again) = _creates(gh)
    assert json.loads(again[1])["labels"] == ["agent", "spec-only"]
    assert "<!-- agentdeck-new-work press-0001 -->" in json.loads(again[1])["body"]
    assert new_work.is_draft_only(json.loads(again[1])["body"])
    assert _start_of(app, 77).result["token"] == "wc-new:press-0001"
    # Pressed again, it is filed already: nothing is read or created.
    assert "Already filed" in client.post("/works/new/retry", data={"press": "press-0001"}).text
    assert "Already filed" in _file(client).text and "issues/77" in _file(client).text
    assert len(lookups) == 1 and len(_creates(gh)) == 2


def test_a_retry_finds_the_issue_by_its_marker_and_creates_nothing(tmp_path, monkeypatch):
    from agentdeck.web import new_work_start
    from agentdeck.web.routes_controller import controller_store

    app, gh = _app(tmp_path, monkeypatch, gh=_Gh(TimeoutError()))
    _early(app, monkeypatch, tmp_path)
    client = _client(app)

    response = _file(client)

    assert response.status_code == 202 and "may not have been filed" in response.text
    assert 'name="press" value="press-0001"' in response.text
    # GitHub cannot be read: nothing is created.
    _lists(monkeypatch, (1, b""))
    unread = client.post("/works/new/retry", data={"press": "press-0001"})
    assert unread.status_code == 409 and "could not be read" in unread.text
    assert 'value="press-0001"' in unread.text
    # A filing of it under way holds the retry.
    store = controller_store(SimpleNamespace(app=app))
    assert store.claim("nw-file:press-0001", "other", new_work_start.FILING_CLAIM_S, time.time())
    held = client.post("/works/new/retry", data={"press": "press-0001"})
    assert held.status_code == 202 and "under way" in held.text
    store.drop("nw-file:press-0001", "other")
    listing = [
        {"html_url": "https://github.com/eerovil/agentdeck/pull/80",
         "pull_request": {}, "body": new_work.marker("press-0001")},
        {"html_url": "https://github.com/eerovil/agentdeck/issues/79", "body": "other"},
        {"html_url": "https://github.com/eerovil/agentdeck/issues/78",
         "body": "x\n\n" + new_work.marker("press-0001")},
    ]
    _lists(monkeypatch, (0, json.dumps(listing).encode()))
    # The create had landed: the Controller heard of #78 and sent its own start meanwhile.
    from agentdeck.work_controller import policy as p

    work = "github_issue:eerovil/agentdeck#78"
    assert store.reserve(p.start_intent(work), work, "wc_start", {})
    assert store.mark_sent(p.start_intent(work))

    found = client.post("/works/new/retry", data={"press": "press-0001"})

    assert found.status_code == 200 and "Found it filed: eerovil/agentdeck#78" in found.text
    # Not "its agent is told": the person learns two agents may run.
    assert "it may run beside another agent (the Work Controller had already" in found.text
    assert "its agent is told" not in found.text
    assert len(_creates(gh)) == 1  # only the first, unanswered one
    assert "new_work" not in _start_of(app, 78).result
    assert client.post("/works/new/retry", data={"press": "press-0009"}).status_code == 409


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_press_whose_agent_started_stays_and_links_its_chat_on_a_phone(
    tmp_path, monkeypatch
):
    """New work from a chat, where the agent starts beside the create: the page stays
    (#6041), the receipt links that agent's chat, and the words are not kept as a draft."""
    import os

    from conftest import async_playwright
    from test_web import _live_server

    from agentdeck.web import new_work_start

    app, _gh = _app(tmp_path, monkeypatch)
    _early(app, monkeypatch, tmp_path)
    started = "claude_code:test:sid1"
    key = "claude_code:test:sid2"
    state = app.state.app_state
    state.update_session(dataclasses.replace(state.sessions[started], key=key, session_id="sid2"))
    state.add_issue(key, IssueRef("eerovil/agentdeck", 2400))
    start_agent = new_work_start.start_agent

    async def bind_later(request, repo, into, press, body, **picked):
        answer = await start_agent(request, repo, into, press, body)
        await asyncio.sleep(0.5)  # the provider names the chat after the receipt is drawn
        state.bind_session_token(new_work_start.token_of(press), started)
        return answer

    monkeypatch.setattr(new_work_start, "start_agent", bind_later)
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 844},
                                      service_workers="block")
        await page.goto(base + f"/sessions/{key}")
        await page.click(".chat-more-open")
        box = page.locator("details#session-new-work")
        await box.locator("summary").click()
        form = box.locator("form")
        await form.locator('textarea[name="message"]').fill("Chart labels overlap")
        await form.locator('button[type="submit"]').click()
        link = box.locator('[data-new-work-receipt="sent"] [data-new-work-chat]')
        await link.wait_for()
        await page.wait_for_timeout(300)
        assert page.url == base + f"/sessions/{key}"
        assert await form.locator('textarea[name="message"]').input_value() == ""
        if shots:
            await box.screenshot(path=os.path.join(shots, "new-work-stays.png"))
        drafts = await page.evaluate(
            "() => Object.keys(sessionStorage).filter(k => k.includes('/works/new'))"
        )
        assert drafts == []
        await link.click()
        await page.wait_for_url(base + state.chat_path_for_session(started))
        await browser.close()


async def test_the_chat_link_pressed_before_the_bind_lands_in_the_chat(tmp_path, monkeypatch):
    """The receipt's link used to land on the chat list when pressed
    in the two seconds before the provider named the chat (#5891). It waits for the bind."""
    import httpx

    from agentdeck.web import new_work_start, routes_works

    monkeypatch.setattr(routes_works, "WORK_CHAT_POLL_S", 0.01)
    app, _gh = _app(tmp_path, monkeypatch)
    _early(app, monkeypatch, tmp_path)
    assert _file(_client(app)).status_code == 200
    await asyncio.gather(*list(new_work_start._STARTS))
    state = app.state.app_state
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        pressed = asyncio.create_task(client.get("/sessions/starting/wc-new:press-0001"))
        for _ in range(5):
            await asyncio.sleep(0.02)
        assert not pressed.done()
        state.bind_session_token("wc-new:press-0001", "claude_code:test:sid1")
        response = await pressed

    assert response.status_code == 303
    assert response.headers["location"] == state.chat_path_for_session("claude_code:test:sid1")


def test_a_chat_link_whose_early_start_did_not_start_opens_the_works_chat(tmp_path, monkeypatch):
    app, _gh = _app(tmp_path, monkeypatch)
    _early(app, monkeypatch, tmp_path, {"early": "none", "reason": "checkout: no disk"})
    client = _client(app)
    assert _file(client).status_code == 200

    response = client.get("/sessions/starting/wc-new:press-0001", follow_redirects=False)

    # Not the chat list: the Work's chat, which is the Controller's own agent once it starts.
    assert response.status_code == 303
    assert response.headers["location"] == "/works/github_issue:eerovil%2Fagentdeck%2377/chat"


def test_an_early_start_that_did_not_start_leaves_the_start_to_the_controller(
    tmp_path, monkeypatch
):
    app, _gh = _app(tmp_path, monkeypatch)
    _early(app, monkeypatch, tmp_path, {"early": "none", "reason": "checkout: no disk"})

    response = _file(_client(app))

    assert response.status_code == 200
    # Linked first, then found refused: the Controller's own start is ready to send.
    start = _start_of(app, 77)
    assert (start.outcome, start.phase, start.result) == (None, "new", {"phase": "new"})


MAIN, ALT, CODEX = "claude_code:test", "claude_code:alt", "codex:cx"


@pytest.fixture
def three_accounts(tmp_path, monkeypatch):
    """The deck with two Claude accounts and a Codex one, the repository preferring the first,
    their usage readable, and a runtime that records each start. Usage: ``use(account, pct)``."""
    from test_work_controller import _usage

    from agentdeck.config import WorkControllerConfig, WorkControllerRepository
    from agentdeck.models import Account, InjectResult
    from agentdeck.web import new_work_start

    app, _gh = _app(tmp_path, monkeypatch)
    _startable(app, monkeypatch)
    app.state.accounts.insert(1, Account(ALT, "claude_code", "alt", tmp_path))
    repo = WorkControllerRepository(
        repository="eerovil/agentdeck", checkout=str(tmp_path / "co"), account=MAIN
    )
    app.state.config.work_controller = WorkControllerConfig(
        enabled=True, dispatch=True, repositories=[repo]
    )
    cache = tmp_path / "usage"
    cache.mkdir()
    app.state.config.usage.shared_cache_dir = str(cache)
    app.sent, app.answer = [], InjectResult(True, session_id="s")

    async def prepare(repo, number, *, name="", branch=""):
        return tmp_path

    async def start_new(account, provider, cwd, text, **kwargs):
        app.sent.append((account.key, kwargs["model"], kwargs["effort"]))
        return InjectResult(True)

    async def new_start_answer(account_key):
        return app.answer

    monkeypatch.setattr(new_work_start, "prepare_worktree", prepare)
    monkeypatch.setattr(new_work_start, "refresh_for_start", lambda *args: None)
    monkeypatch.setattr(app.state.injector, "start_new", start_new)
    monkeypatch.setattr(app.state.injector, "new_start_answer", new_start_answer)
    return app, lambda account, pct, hours=48.0: _usage(cache, account, pct, hours)


@pytest.mark.parametrize(
    ("usage", "pinned", "chosen"),
    [
        ({MAIN: 95.0, ALT: 60.0, CODEX: 20.0}, [], CODEX),
        ({MAIN: 95.0, ALT: 20.0, CODEX: 60.0}, [], ALT),
        ({MAIN: 40.0, ALT: 40.0, CODEX: 40.0}, [], MAIN),
        ({}, [], MAIN),
        ({MAIN: 95.0, ALT: 20.0, CODEX: 20.0}, [MAIN], MAIN),
    ],
    ids=["codex has most", "alt has most", "all equal", "nothing readable", "pinned"],
)
def test_a_press_starts_on_the_account_the_shared_ranking_names(
    three_accounts, usage, pinned, chosen
):
    from agentdeck.web.routes_controller import controller_store

    app, use = three_accounts
    app.state.config.work_controller.repositories[0].accounts = pinned
    for account, pct in usage.items():
        use(account, pct)
    client = _client(app)

    assert _file(client).status_code == 200

    assert [account for account, *_ in app.sent] == [chosen]
    press = controller_store(SimpleNamespace(app=app)).new_work("press-0001")
    assert press.result["account"] == _start_of(app, 77).result["account"] == chosen
    # The same press again, after the usage turned round: the first answer, no second start.
    for account in (MAIN, ALT, CODEX):
        use(account, 1.0 if account != chosen else 99.0)
    assert "Already filed" in _file(client).text and len(app.sent) == 1


def test_a_press_still_starts_with_every_account_full(three_accounts):
    app, use = three_accounts
    for account, hours in ((MAIN, 48.0), (ALT, 10.0), (CODEX, 30.0)):
        use(account, 100.0, hours)

    _file(_client(app))

    assert [account for account, *_ in app.sent] == [ALT]  # the one that clears first


def test_a_press_whose_start_was_refused_leaves_the_account_to_the_controller(three_accounts):
    from agentdeck.models import InjectResult

    app, _use = three_accounts
    app.answer = InjectResult(False, "at_capacity")

    _file(_client(app))

    assert _start_of(app, 77).result == {"phase": "new"}


def test_a_press_with_no_account_to_start_on_still_files_its_issue(three_accounts, monkeypatch):
    from agentdeck.providers import PROVIDERS

    app, _use = three_accounts
    for provider in ("claude_code", "codex"):
        monkeypatch.setattr(PROVIDERS[provider], "can_start_session", lambda account: False)

    filed = _file(_client(app))

    assert filed.status_code == 200 and "its agent waits: no account may start it" in filed.text
    assert "open the Work chat" not in filed.text
    assert app.sent == [] and _start_of(app, 77) is None  # the Controller starts it


def _picked(client, action_id="press-0001", **pick):
    data = {"message": "Fix it", "repository": "eerovil/agentdeck", "client_action_id": action_id}
    return client.post("/works/new", data=data | pick)


def _choice_of(app):
    from agentdeck.web.routes_controller import store_of

    return store_of(app).start_choice("github_issue:eerovil/agentdeck#77")


@pytest.mark.parametrize(
    ("pick", "started"),
    [
        ({"account_key": ALT, "model": "opus", "effort": "high"}, (ALT, "opus", "high")),
        ({"account_key": ALT}, (ALT, None, None)),
        ({"account_key": CODEX}, (CODEX, None, None)),
        # Claude's menu, so a Claude account, though Codex has the most room.
        ({"model": "opus"}, (MAIN, "opus", None)),
        ({"effort": "high"}, (MAIN, None, "high")),
    ],
)
def test_a_job_runs_on_the_account_model_and_effort_picked_for_it(three_accounts, pick, started):
    app, use = three_accounts
    for account, pct in ((MAIN, 40.0), (ALT, 60.0), (CODEX, 10.0)):
        use(account, pct)
    client = _client(app)

    assert _picked(client, **pick).status_code == 200

    assert app.sent == [started]
    assert {k: v for k, v in _choice_of(app)._asdict().items() if v} == pick
    # For that one job: the next goes by the ranking again.
    _picked(client, "press-0002")
    assert app.sent[1:] == [(CODEX, None, None)]


@pytest.mark.parametrize(
    ("pick", "why"),
    [
        ({"account_key": "claude_code:gone"}, "claude_code:gone cannot start a job"),
        ({"account_key": CODEX}, "codex:cx cannot start a job"),
        ({"account_key": ALT, "model": "gpt-none"}, "does not offer the model"),
        ({"effort": "sideways"}, "does not offer the effort"),
    ],
    ids=["unknown", "not the repository's", "model", "effort"],
)
def test_a_pick_that_cannot_be_followed_files_nothing_and_says_why(three_accounts, pick, why):
    app, _use = three_accounts
    app.state.config.work_controller.repositories[0].accounts = [MAIN, ALT]

    answer = _picked(_client(app), **pick)

    assert answer.status_code == 422 and why in answer.text
    assert "X-AgentDeck-New-Work" not in answer.headers  # the form keeps the words
    assert app.sent == [] and app.state.control_db.work_action("press-0001") is None


def test_a_job_picked_onto_a_full_account_waits_for_it(three_accounts):
    app, use = three_accounts
    use(ALT, 100.0, 10.0)
    client = _client(app)

    for text in ("its agent waits: claude_code:alt is full", "Already filed"):
        answer = _picked(client, account_key=ALT)
        assert answer.status_code == 200 and text in answer.text
        assert "open the Work chat" not in answer.text
    assert app.sent == [] and _start_of(app, 77) is None
    assert _choice_of(app).account_key == ALT  # what the Controller's start reads


def test_a_waiting_job_whose_issue_was_not_filed_keeps_the_words(three_accounts, monkeypatch):
    app, use = three_accounts
    use(ALT, 100.0, 10.0)
    monkeypatch.setattr(gh_cli, "run_once", _Gh((1, b"", b"HTTP 422: no")))
    client = _client(app)

    for _ in range(2):  # and the same press again
        answer = _picked(client, account_key=ALT)
        assert answer.status_code == 409 and "Not filed" in answer.text
        assert "X-AgentDeck-New-Work" not in answer.headers
        assert "open the Work chat" not in answer.text and "agent is starting" not in answer.text


def test_a_refused_start_keeps_its_pick_for_the_controller(three_accounts):
    from agentdeck.models import InjectResult

    app, _use = three_accounts
    app.answer = InjectResult(False, "at_capacity")

    _picked(_client(app), account_key=ALT, model="opus")

    assert _start_of(app, 77).result == {"phase": "new"}
    assert _choice_of(app)[:2] == (ALT, "opus")


def test_a_picked_works_chat_is_never_moved_and_an_unread_pick_is_not_no_pick(
    three_accounts, monkeypatch
):
    import sqlite3

    from agentdeck.chat_start import session_start_choice
    from agentdeck.web.routes_controller import store_of

    app, _use = three_accounts
    _picked(_client(app), account_key=ALT)
    store = store_of(app)
    key = f"{ALT}:sid9"
    work = "github_issue:eerovil/agentdeck#77"
    assert store.record_started(work, f"wc-start:{work}", key)

    assert session_start_choice(app, key).account_key == ALT
    assert session_start_choice(app, f"{ALT}:a-helper") is None

    def broken(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "start_choice", broken)
    with pytest.raises(sqlite3.OperationalError):
        session_start_choice(app, key)


def test_every_start_and_move_reads_the_controllers_list_of_accounts(three_accounts):
    from agentdeck.chat_start import work_accounts

    app, _use = three_accounts

    def listed(repository):
        return [account.key for account in work_accounts(app, repository)]

    assert listed("EeroVil/AgentDeck") == [MAIN, ALT, CODEX]
    repo = app.state.config.work_controller.repositories[0]
    repo.account = CODEX
    assert listed("eerovil/agentdeck") == [CODEX, MAIN, ALT]
    repo.accounts = [ALT]
    assert listed("eerovil/agentdeck") == [ALT]
    # One the Controller does not manage names no account: the deck's all.
    assert listed("someone/else") == [MAIN, ALT, CODEX]


def test_a_project_model_is_not_given_to_an_account_that_lacks_it(three_accounts, monkeypatch):
    from agentdeck import poller_ops

    app, use = three_accounts
    monkeypatch.setattr(poller_ops, "work_models", lambda root: {"eerovil/agentdeck": "sonnet"})
    client = _client(app)
    _file(client)
    use(MAIN, 95.0)
    use(ALT, 95.0)
    use(CODEX, 20.0)
    _file(client, action_id="press-0002")

    assert [(account, model) for account, model, _ in app.sent] == [
        (MAIN, "sonnet"), (CODEX, None)
    ]


def test_the_early_agent_starts_on_its_own_branch_with_what_was_asked(tmp_path, monkeypatch):
    from agentdeck.config import WorkControllerRepository
    from agentdeck.models import InjectResult
    from agentdeck.web import new_work_start

    app, _gh = _app(tmp_path, monkeypatch)
    repo = WorkControllerRepository(
        repository="eerovil/agentdeck", checkout=str(tmp_path / "co"), account="claude_code:test"
    )
    prepared, sent = [], []

    async def prepare(repo, number, *, name="", branch=""):
        prepared.append((number, name, branch))
        return tmp_path / "co" / ".worktrees" / name

    async def start_new(account, provider, cwd, text, **kwargs):
        sent.append((account.key, cwd, text, kwargs))
        return InjectResult(True)

    answers = [InjectResult(True, session_id="s")]

    async def new_start_answer(account_key):
        return answers.pop(0)

    monkeypatch.setattr(new_work_start, "prepare_worktree", prepare)
    _startable(app, monkeypatch)
    refreshed = []
    monkeypatch.setattr(
        new_work_start, "refresh_for_start", lambda config, repo: refreshed.append(repo)
    )
    app.state.injector = SimpleNamespace(start_new=start_new, new_start_answer=new_start_answer)
    request = SimpleNamespace(app=app)

    answer = asyncio.run(new_work_start.start_agent(request, repo, None, "press-0001", "Fix it"))

    folder = new_work_start.folder_of("press-0001")
    assert answer == {"early": "started"}
    assert prepared == [(0, folder, f"agent/{folder}")]
    ((account, cwd, text, kwargs),) = sent
    assert account == "claude_code:test" and cwd.name == folder
    assert "Its GitHub issue is being filed\nright now" in text and "\n\nFix it\n\n" in text
    assert f"on branch agent/{folder}" in text and "<the issue the deck names>" in text
    assert kwargs["session_token"] == kwargs["client_action_id"] == "wc-new:press-0001"
    assert kwargs["role"] == "work"
    # A person pressed it: a full account does not refuse it (#6022).
    assert kwargs["past_cap"] is True
    # What the runtime answers counts, not that the start was queued (#6022).
    for given, early in (
        (InjectResult(False, "at_capacity"), "none"),
        (InjectResult(False, "no answer", write_uncertain=True), "uncertain"),
        (None, "uncertain"),
    ):
        answers.append(given)
        got = asyncio.run(new_work_start.start_agent(request, repo, None, "press-0001", "x"))
        assert got["early"] == early
    # No such account on this deck: nothing starts, and the Controller starts it later.
    other = repo.model_copy(update={"accounts": ["codex:none"]})
    app.state.config.work_controller.repositories = [other]
    none = asyncio.run(new_work_start.start_agent(request, other, None, "p", "x"))
    assert none["early"] == "none"
    # Only the start that began refreshes the project's shared checkouts (#6396).
    assert refreshed == ["eerovil/agentdeck"]
