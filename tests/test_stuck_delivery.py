"""A send into a working directory that is gone is refused with the reason.

A CLI started there takes the message, writes nothing to its transcript and goes
back to idle. Nothing errors, so the row would wait for it forever.
"""

from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient

from agentdeck.app import create_app
from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, InjectConfig
from agentdeck.models import (
    Capability,
    InjectResult,
    Session,
    SessionStatus,
)

pytestmark = pytest.mark.anyio


def _app(tmp_path, *, cwd, thinking=False, capabilities=frozenset()):
    config = AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "history.db")),
        inject=InjectConfig(enabled=True, max_message_chars=200),
        accounts=[
            AccountConfig(
                provider="claude_code", label="test", config_dir=str(tmp_path / "claude")
            )
        ],
    )
    app = create_app(config)
    app.state.app_state.update_session(
        Session(
            "claude_code:test:sid",
            "claude_code:test",
            "sid",
            SessionStatus.IDLE,
            cwd=cwd,
            thinking=thinking,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT})
            | capabilities,
        )
    )
    return app


async def _send(app, text="hello"):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(
            "/sessions/claude_code:test:sid/inject",
            data={"message": text},
            headers={"origin": "http://test"},
        )


async def test_a_send_into_a_deleted_working_directory_is_refused_not_swallowed(
    tmp_path,
):
    """The worktree case: the chat cannot be woken there, so say so now."""
    app = _app(tmp_path, cwd=tmp_path / "worktree-that-was-removed")
    sent = []

    async def start(account, session, provider, message, images=None, **kwargs):
        sent.append(message)
        return InjectResult(True)

    app.state.injector.start = start
    refused = await _send(app)

    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert "no longer exists" in detail
    assert "worktree-that-was-removed" in detail
    # Nothing queued, so there is no optimistic row left waiting on a transcript
    # event that was never going to arrive.
    assert sent == []


async def test_a_deleted_worktree_chat_its_runtime_can_move_sends_to_the_same_chat(
    tmp_path,
):
    """#2524: the runtime resumes the chat in its repository, so the send goes through."""
    repository = tmp_path / "project"
    (repository / ".git").mkdir(parents=True)
    app = _app(
        tmp_path,
        cwd=repository / ".worktrees" / "issue-7",
        capabilities=frozenset({Capability.RESUME_ELSEWHERE}),
    )
    sent = []

    async def start(account, session, provider, message, images=None, **kwargs):
        sent.append((session.key, message))
        return InjectResult(True)

    app.state.injector.start = start
    response = await _send(app)

    assert response.status_code == 202, response.text
    assert sent == [("claude_code:test:sid", "hello")]


async def test_a_movable_chat_with_no_repository_above_it_is_still_refused(
    tmp_path, monkeypatch
):
    from agentdeck import chat_cwd

    # The test host may place pytest below a repository checkout; make the
    # no-repository case explicit.
    monkeypatch.setattr(chat_cwd, "continued_chat_cwd", lambda _cwd: None)
    app = _app(
        tmp_path,
        cwd=tmp_path / "worktree-that-was-removed",
        capabilities=frozenset({Capability.RESUME_ELSEWHERE}),
    )
    sent = []

    async def start(account, session, provider, message, images=None, **kwargs):
        sent.append(message)
        return InjectResult(True)

    app.state.injector.start = start
    refused = await _send(app)

    assert refused.status_code == 409
    assert "Continue in new chat" in refused.json()["detail"]
    assert sent == []


async def test_a_chat_the_deck_does_not_run_says_why_once_its_directory_is_gone(
    tmp_path,
):
    """No INJECT and no directory: the reason, not a bare "unavailable" (#2524)."""
    app = _app(tmp_path, cwd=tmp_path / "gone")
    session = app.state.app_state.sessions["claude_code:test:sid"]
    app.state.app_state.update_session(
        replace(session, capabilities=frozenset({Capability.TRANSCRIPT}))
    )
    refused = await _send(app)

    assert refused.status_code == 409
    assert "no longer exists" in refused.json()["detail"]


async def test_a_chat_whose_directory_is_there_still_sends(tmp_path):
    app = _app(tmp_path, cwd=tmp_path)

    async def start(account, session, provider, message, images=None, **kwargs):
        return InjectResult(True)

    app.state.injector.start = start
    assert (await _send(app)).status_code == 202


async def test_a_running_turn_is_not_refused_over_its_directory(tmp_path):
    """Its process is already up; a stale idea of the cwd must not cost a message."""
    app = _app(tmp_path, cwd=tmp_path / "gone", thinking=True)

    async def start(account, session, provider, message, images=None, **kwargs):
        return InjectResult(True)

    app.state.injector.start = start
    assert (await _send(app)).status_code == 202


def _row(app, *, busy=False):
    """The one waiting message, as the kiosk draws it."""
    key = "claude_code:test:sid"
    app.state.injector._snapshot(key)
    (item,) = app.state.injector.status(key).items
    row = app.state.templates.env.get_template("partials/pending_message.html")
    return row.render(item=item, session_key=key, session_busy=busy)
