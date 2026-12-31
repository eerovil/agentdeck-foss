"""Roll a chat back to before one of the person's messages (#3474)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from agentdeck.app import create_app
from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, InjectConfig
from agentdeck.models import Capability, Session, SessionStatus
from agentdeck.pending_events import with_notes
from agentdeck.providers import PROVIDERS
from agentdeck.providers.claude_code import transcripts as claude_transcripts
from agentdeck.transcript_rollbacks import HIDDEN
from agentdeck.wake_on import WakeRequest


def _line(kind: str, uuid: str, parent: str | None, content) -> dict:
    return {
        "type": kind,
        "uuid": uuid,
        "parentUuid": parent,
        "message": {"role": kind, "content": content},
    }


def _transcript(path: Path) -> Path:
    rows = [
        _line("user", "u1", None, "remember APPLE"),
        _line("assistant", "r1", "u1", [{"type": "text", "text": "OK"}]),
        {"type": "attachment", "uuid": "a1", "parentUuid": "r1"},
        {"type": "queue-operation"},
        _line("user", "u2", "a1", "remember BANANA"),
        _line("assistant", "r2", "u2", [{"type": "tool_use", "id": "t", "name": "Bash"}]),
        _line("user", "u3", "r2", [{"type": "tool_result", "content": "ok"}]),
        _line("assistant", "r3", "u3", [{"type": "text", "text": "OK"}]),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def test_a_card_shows_the_persons_words_not_the_notes_ahead_of_them(tmp_path):
    path = tmp_path / "chat.jsonl"
    text = with_notes(["Job passed. " * 40], "Why so slow?")
    for content in (text, [{"type": "text", "text": text}]):
        path.write_text(json.dumps(_line("user", "u1", None, content)) + "\n")
        assert claude_transcripts.transcript_meta(path).last_prompt == "Why so slow?"


def _app(tmp_path):
    config = AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "history.db")),
        inject=InjectConfig(enabled=True, max_message_chars=500),
        accounts=[AccountConfig(provider="claude_code", label="test", config_dir=str(tmp_path))],
    )
    app = create_app(config)
    app.state.app_state.update_session(
        Session(
            "claude_code:test:sid",
            "claude_code:test",
            "sid",
            SessionStatus.IDLE,
            cwd=tmp_path,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
        )
    )
    return app


def _wait(chat_id: str, wait_id: str, registered_at: float) -> WakeRequest:
    return WakeRequest(
        wait_id,
        "claude_code:test:sid",
        chat_id,
        "time",
        "",
        registered_at=registered_at,
        note=wait_id,
    )


async def test_a_claude_read_leaves_rolled_back_lines_out(tmp_path, monkeypatch):
    claude = PROVIDERS["claude_code"]
    path = _transcript(tmp_path / "chat.jsonl")
    monkeypatch.setattr(claude, "_transcript_path", lambda account, session: path)
    # The shared on-disk render cache is not what this is about, and warming it is slow.
    monkeypatch.setattr(
        claude,
        "_read_transcript_file",
        lambda path, after: [
            event for event in claude_transcripts.read_events(path).events if event.seq > after
        ],
    )
    session = Session("claude_code:test:sid", "claude_code:test", "sid", SessionStatus.IDLE)
    account = SimpleNamespace(key="claude_code:test", root=tmp_path)
    HIDDEN.replace_all([("claude_code:test:sid", 5, 8)])
    try:
        shown = [event.seq for event in await claude.read_transcript(account, session)]
        detail = await claude.load_transcript(account, session)
        last = await claude.last_event(account, session)
    finally:
        HIDDEN.replace_all([])
    assert shown and max(shown) < 5
    assert [event.seq for event in detail.events] == shown
    assert last is not None and last.seq == max(shown)
