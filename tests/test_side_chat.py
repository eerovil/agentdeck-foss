"""Side chats: a new chat cut from another chat's history after one finished turn (#2485)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from chat_rows import reserve_cut, save
from told_texts import SHELF
from worker_harness import claude_host, settle

from agentdeck.app import create_app
from agentdeck.chat_state import State, Why, Word
from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, InjectConfig
from agentdeck.db import Db
from agentdeck.models import (
    Account,
    Capability,
    ForkFrom,
    Session,
    SessionStatus,
)
from agentdeck.providers import PROVIDERS
from agentdeck.providers.claude_code import transcripts as claude_transcripts
from agentdeck.providers.codex import transcripts as codex_transcripts
from agentdeck.providers.codex.appserver import AppServerError, CodexAppServer
from agentdeck.providers.delivery import DeliveryReceipts


def _jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _assistant(uuid: str, *blocks: dict, stop: str = "end_turn") -> dict:
    return {
        "type": "assistant",
        "uuid": uuid,
        "message": {"role": "assistant", "content": list(blocks), "stop_reason": stop},
    }


def _text(value: str) -> dict:
    return {"type": "text", "text": value}


def _prompt(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _tool_result() -> dict:
    return {
        "type": "user",
        "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]},
    }


# --- where a cut can go ------------------------------------------------------


def test_claude_cut_only_after_a_reply_that_ends_its_turn(tmp_path, monkeypatch):
    path = _jsonl(
        tmp_path / "s.jsonl",
        [
            _prompt("first"),  # 1
            _assistant("a-mid", _text("looking"), stop="tool_use"),  # 2
            _assistant("a-tool", {"type": "tool_use", "name": "Bash"}, stop="tool_use"),  # 3
            _tool_result(),  # 4: a tool result is not a new prompt
            {"type": "last-prompt"},  # 5
            _assistant("a-end", _text("done")),  # 6
            {"type": "queue-operation", "operation": "enqueue", "content": "x"},  # 7
            _prompt("second"),  # 8
            _assistant("b-end", _text("again")),  # 9
        ],
    )
    assert claude_transcripts.fork_ref(path, 2) is None  # more of the turn follows
    assert claude_transcripts.fork_ref(path, 3) is None  # not a reply with text
    assert claude_transcripts.fork_ref(path, 4) is None  # not an assistant line
    assert claude_transcripts.fork_ref(path, 6) == "a-end"
    assert claude_transcripts.fork_ref(path, 9) == "b-end"
    # The newest turn may still be running; only the live session can say.
    assert claude_transcripts.fork_ref(path, 9, turn_finished=False) is None
    assert claude_transcripts.fork_ref(path, 6, turn_finished=False) == "a-end"
    assert claude_transcripts.fork_ref(path, 0) is None
    assert claude_transcripts.fork_ref(path, 99) is None
    assert claude_transcripts.fork_ref(tmp_path / "missing.jsonl", 6) is None
    # A Work's side chat (#4199) picks the newest reply itself, even mid-turn.
    assert claude_transcripts.newest_fork(path) == (9, "b-end")
    assert claude_transcripts.newest_fork(path, turn_finished=False) == (6, "a-end")
    # Nor is it taken for finished while nobody can tell what the chat does (#6721).
    claude = PROVIDERS["claude_code"]
    monkeypatch.setattr(claude, "_transcript_path", lambda account, session: path)
    chat = Session("claude_code", "main", "s", SessionStatus.LIVE)
    assert claude.newest_fork(None, chat) == (9, "b-end")
    chat.told = State(Word.NOT_KNOWN, Why.NOT_READ, chat.key, confirmed=False)
    assert claude.newest_fork(None, chat) == (6, "a-end")
    assert claude.fork_ref(None, chat, 9) is None
    working = _jsonl(
        tmp_path / "working.jsonl",
        [
            *[json.loads(line) for line in path.read_text().splitlines()],
            _prompt("third"),  # 10
            _assistant("c-mid", _text("running the tests"), stop="tool_use"),  # 11
            _assistant("c-tool", {"type": "tool_use", "name": "Bash"}, stop="tool_use"),  # 12
            _tool_result(),  # 13
        ],
    )
    assert claude_transcripts.newest_fork(working, turn_finished=False) == (9, "b-end")
    assert claude_transcripts.fork_ref(working, 9, turn_finished=False) == "b-end"
    assert claude_transcripts.newest_fork(tmp_path / "missing.jsonl") is None
    fresh = _jsonl(tmp_path / "new.jsonl", [_prompt("hi")])
    assert claude_transcripts.newest_fork(fresh) is None


def test_claude_cut_never_goes_before_a_compaction(tmp_path):
    """A resumed chat starts at its newest compaction, so Claude cannot find a cut before
    it ("No message found with message.uuid"): a Work's side chat of a long turn that
    compacted on its way failed to start (#4199)."""
    compaction = {"type": "system", "subtype": "compact_boundary", "parentUuid": None}
    summary = {
        "type": "user",
        "isCompactSummary": True,
        "message": {"role": "user", "content": "This session is being continued..."},
    }
    rows = [
        _prompt("first"),  # 1
        _assistant("a-end", _text("done")),  # 2
        _prompt("second"),  # 3
        _assistant("b-tool", {"type": "tool_use", "name": "Bash"}, stop="tool_use"),  # 4
        _tool_result(),  # 5
        compaction,  # 6
        summary,  # 7
        _assistant("b-mid", _text("still on it"), stop="tool_use"),  # 8
        _assistant("b-tool2", {"type": "tool_use", "name": "Bash"}, stop="tool_use"),  # 9
        _tool_result(),  # 10
    ]
    running = _jsonl(tmp_path / "running.jsonl", rows)
    assert claude_transcripts.fork_ref(running, 2) is None
    assert claude_transcripts.fork_ref(running, 2, turn_finished=False) is None
    # The running turn is the only one since: its words so far, not a refusal.
    assert claude_transcripts.newest_fork(running, turn_finished=False) == (8, "b-mid")
    just = _jsonl(tmp_path / "just.jsonl", rows[:7])
    assert claude_transcripts.newest_fork(just, turn_finished=False) is None
    done = _jsonl(
        tmp_path / "done.jsonl",
        [*rows, _assistant("b-end", _text("finished")), _prompt("third")],  # 11, 12
    )
    assert claude_transcripts.newest_fork(done, turn_finished=False) == (11, "b-end")
    assert claude_transcripts.fork_ref(done, 11) == "b-end"
    # With no compaction, a chat's first running turn is cut at its words so far too (#4314),
    # and before it has written any text there is nothing to cut at.
    first = _jsonl(tmp_path / "first.jsonl", [rows[0], *rows[7:10]])
    assert claude_transcripts.newest_fork(first, turn_finished=False) == (2, "b-mid")
    tools_only = _jsonl(tmp_path / "tools.jsonl", [rows[0], *rows[8:10]])
    assert claude_transcripts.newest_fork(tools_only, turn_finished=False) is None


def test_claude_cut_refuses_an_api_error_reply(tmp_path):
    error = _assistant("err", _text("API Error: 529"))
    error["isApiErrorMessage"] = True
    path = _jsonl(tmp_path / "s.jsonl", [_prompt("hi"), error])
    assert claude_transcripts.fork_ref(path, 2) is None


def _codex_rows(*, finish_second: bool) -> list[dict]:
    def started(turn: str) -> dict:
        return {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn}}

    def message(role: str, text: str) -> dict:
        return {
            "type": "response_item",
            "payload": {"type": "message", "role": role, "content": [{"text": text}]},
        }

    def complete(turn: str) -> dict:
        return {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn}}

    rows = [
        {"type": "session_meta", "payload": {"id": "thread"}},  # 1
        started("t1"),  # 2
        message("user", "hi"),  # 3
        message("assistant", "thinking aloud"),  # 4
        message("assistant", "answer one"),  # 5
        complete("t1"),  # 6
        started("t2"),  # 7
        message("user", "more"),  # 8
        message("assistant", "answer two"),  # 9
    ]
    if finish_second:
        rows.append(complete("t2"))  # 10
    return rows


def test_codex_cut_only_after_a_completed_turns_last_message(tmp_path):
    path = _jsonl(tmp_path / "r.jsonl", _codex_rows(finish_second=True))
    assert codex_transcripts.fork_turn(path, 4) is None  # another message follows
    assert codex_transcripts.fork_turn(path, 5) == "t1"
    assert codex_transcripts.fork_turn(path, 3) is None  # the person's own message
    assert codex_transcripts.fork_turn(path, 9) == "t2"
    running = _jsonl(tmp_path / "running.jsonl", _codex_rows(finish_second=False))
    assert codex_transcripts.fork_turn(running, 9) is None  # Codex cannot fork a live turn
    assert codex_transcripts.fork_turn(running, 5) == "t1"
    # A Work's side chat (#4199): the newest completed turn's last message, even mid-turn.
    assert codex_transcripts.newest_fork_seq(path) == 9
    assert codex_transcripts.newest_fork_seq(running) == 5
    # A Work's start (#4314): the first turn is running and has replied, but Codex cannot cut
    # a live turn, so there is no cut and the Work's side chat starts empty.
    unanswered = _jsonl(tmp_path / "e.jsonl", _codex_rows(finish_second=False)[:4])
    assert codex_transcripts.newest_fork_seq(unanswered) is None


# --- the Claude worker ---------------------------------------------------------


def test_claude_fork_command_copies_the_source_up_to_the_cut(tmp_path):
    host, _spawned = claude_host(tmp_path)
    fork = ForkFrom("source-sid", "line-uuid")
    texts = {"start_text": "the side chat's own rules", "helper_text": "its helpers' rules"}
    cmd = host._command(None, fork_from=fork, **texts)
    at = cmd.index("--resume")
    assert cmd[at : at + 5] == [
        "--resume",
        "source-sid",
        "--fork-session",
        "--resume-session-at",
        "line-uuid",
    ]
    # The rules, with its role and token, are its own at each start: its copied history
    # already holds the source's (#2576).
    assert cmd[cmd.index("--append-system-prompt") + 1] == texts["start_text"]
    # A revive of the side chat later resumes the side chat itself, never the source.
    revived = host._command("side-sid", fork_from=fork, **texts)
    assert revived[-2:] == ["--resume", "side-sid"]
    assert "--fork-session" not in revived


def test_a_side_chat_is_a_different_start_from_a_plain_one():
    def fingerprint(fork):
        return DeliveryReceipts.fingerprint(
            "hi",
            cwd="/w",
            fresh=True,
            images=[],
            model=None,
            effort=None,
            permission_mode="plan",
            fork=fork,
        )

    assert fingerprint(None) != fingerprint("s@a")
    assert fingerprint("s@a") != fingerprint("s@b")


async def test_claude_fork_spawns_once_with_the_cut_and_reports_the_new_session(tmp_path):
    host, spawned = claude_host(tmp_path)
    result = await host.deliver(
        "chat-1",
        "what about X?",
        cwd=str(tmp_path),
        fresh=True,
        permission_mode="plan",
        delegated=False,
        fork_from=ForkFrom("source-sid", "line-uuid"),
        session_token="side-token",
    )
    await settle()
    assert result.accepted
    assert result.session_id == "sid-auto-1"
    assert len(spawned) == 1
    assert spawned[0]["kwargs"]["env"]["AGENTDECK_SESSION_TOKEN"] == "side-token"
    args = list(spawned[0]["args"])
    assert args[args.index("--resume") + 1] == "source-sid"
    assert "--fork-session" in args
    assert args[args.index("--resume-session-at") + 1] == "line-uuid"
    assert args[args.index("--permission-mode") + 1] == "plan"
    await host.stop()


async def test_claude_fork_never_falls_back_to_an_empty_chat(tmp_path):
    host, spawned = claude_host(tmp_path)

    async def refuse(*args, **kwargs):
        spawned.append({"args": args})
        raise OSError("claude refused the cut")

    host._process_factory = refuse
    result = await host.deliver(
        "chat-1",
        "what about X?",
        cwd=str(tmp_path),
        fresh=True,
        delegated=False,
        fork_from=ForkFrom("source-sid", "line-uuid"),
    )
    assert not result.accepted
    # One attempt, and it was the fork: no second spawn without the history.
    assert len(spawned) == 1
    await host.stop()


async def test_claude_fork_is_only_a_fresh_start(tmp_path):
    host, spawned = claude_host(tmp_path)
    result = await host.deliver(
        "chat-1",
        "hi",
        cwd=str(tmp_path),
        delegated=False,
        fork_from=ForkFrom("source-sid", "line-uuid"),
    )
    assert not result.accepted
    assert result.reason == "fork_requires_fresh"
    assert spawned == []


# --- the Codex app-server ------------------------------------------------------


def _codex_server(tmp_path: Path) -> CodexAppServer:
    return CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path), persistent_backend=False, shelf=SHELF
    )


async def test_codex_fork_copies_the_thread_through_the_chosen_turn(tmp_path):
    from unittest.mock import AsyncMock

    server = _codex_server(tmp_path)
    server.start = AsyncMock()
    calls = []

    async def request(method, params, **kwargs):
        calls.append((method, params))
        if method == "thread/fork":
            return {"thread": {"id": "side-thread", "status": {"type": "idle"}}}
        if method == "turn/start":
            return {"turn": {"id": "turn-9", "status": "inProgress"}}
        return {}

    server._request = request
    result = await server.start_thread(
        tmp_path,
        "what about X?",
        sandbox="read-only",
        fork_from=ForkFrom("source-thread", "turn-3"),
        session_token="side-token",
    )
    assert result.accepted
    assert result.session_id == "side-thread"
    method, params = calls[0]
    assert method == "thread/fork"
    # The fork carries the side chat's own token, not the source's (#2576).
    assert "Your token: side-token." in params["developerInstructions"]
    assert params["threadId"] == "source-thread"
    assert params["lastTurnId"] == "turn-3"
    assert params["sandbox"] == "read-only"
    assert params["threadSource"] == "agentdeck"
    assert server.owns("side-thread")
    assert [method for method, _params in calls[1:]] == ["thread/inject_items", "turn/start"]


async def test_a_refused_codex_fork_says_why_and_starts_nothing(tmp_path):
    from unittest.mock import AsyncMock

    server = _codex_server(tmp_path)
    server.start = AsyncMock()
    calls = []

    async def request(method, params, **kwargs):
        calls.append(method)
        error = AppServerError("{'code': -32600, 'message': 'turn turn-3 is in progress'}")
        error.rpc_error = {"code": -32600, "message": "turn turn-3 is in progress"}
        raise error

    server._request = request
    result = await server.start_thread(
        tmp_path, "hi", fork_from=ForkFrom("source-thread", "turn-3")
    )
    assert not result.accepted
    # Codex's own sentence, not the JSON-RPC object it came in.
    assert result.reason == "Codex could not make the side chat: turn turn-3 is in progress"
    assert calls == ["thread/fork"]


# --- where the link is kept --------------------------------------------------------


async def _until(done):
    for _ in range(400):
        await settle()
        if done():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("it never came")


def _cut_from(db, session):
    start = db.chats.start_of(target=session)
    return start.source, start.line


def test_fork_link_is_found_once_the_start_names_its_session(tmp_path):
    db = Db(tmp_path / "h.db")
    assert reserve_cut(db, "tok-1", "acct:source", 12, "press-1") == "tok-1"
    # The same press again is the same side chat, never a second one.
    assert reserve_cut(db, "tok-2", "acct:source", 12, "press-1") == "tok-1"
    assert db.chats.start_of(target="acct:side") is None
    db.record_session_token("tok-1", "acct:side")
    assert _cut_from(db, "acct:side") == ("acct:source", 12)
    # A plain chat started under a token of its own is not a side chat.
    db.record_session_token("tok-3", "acct:plain")
    assert db.chats.start_of(target="acct:plain") is None
    # Releasing never drops a side chat that started; only a start that did not.
    save(db, lambda chats: chats.let_go("tok-1"))
    assert _cut_from(db, "acct:side") == ("acct:source", 12)
    assert reserve_cut(db, "tok-4", "acct:source", 3, "press-2") == "tok-4"
    save(db, lambda chats: chats.let_go("tok-4"))
    assert reserve_cut(db, "tok-5", "acct:source", 3, "press-2") == "tok-5"


# --- the route -----------------------------------------------------------------


def _app(tmp_path):
    config = AppConfig(
        history=HistoryConfig(db_path=str(tmp_path / "history.db")),
        inject=InjectConfig(enabled=True, max_message_chars=500),
        accounts=[AccountConfig(provider="codex", label="test", config_dir=str(tmp_path))],
    )
    app = create_app(config)
    app.state.app_state.update_session(
        Session(
            "codex:test:sid",
            "codex:test",
            "sid",
            SessionStatus.IDLE,
            cwd=tmp_path,
            capabilities=frozenset({Capability.TRANSCRIPT, Capability.INJECT}),
        )
    )
    return app


# --- the page ------------------------------------------------------------------


# --- the message box's side chat (#4313) ---------------------------------------


def test_claude_side_chat_copy_ends_at_the_cut(tmp_path):
    path = _jsonl(
        tmp_path / "side.jsonl",
        [_prompt("first"), _assistant("a-end", _text("done")), _prompt("side q")],
    )
    assert claude_transcripts.fork_copy_end(path, "a-end") == 2
    assert claude_transcripts.fork_copy_end(path, "missing") == 0
    assert claude_transcripts.fork_copy_end(tmp_path / "gone.jsonl", "a-end") == 0
