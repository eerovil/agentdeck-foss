"""A Codex chat holds its own AgentDeck guide, and so its session token (#5703, #5709)."""

import json
import logging
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from told_texts import SHELF, told

from agentdeck.db import Db
from agentdeck.models import Account
from agentdeck.providers.base import ForkFrom
from agentdeck.providers.codex.appserver import AppServerError, CodexAppServer
from agentdeck.providers.codex.guide_context import HEAD_LINES, started_role
from agentdeck.providers.session_roles import (
    GUIDE_OPENING,
    relocation_notice,
    wrap_session_guide,
)
from agentdeck.rule_shelf import Shelf
from agentdeck.rule_text import start_block

TOKEN = "0123456789abcdef0123456789abcdef"
THREAD = "thread-1"


#: How the guide of a chat started before the rules had names (#6675) gives its role.
ROLE_LINES = {
    "primary": "Session role: primary user-facing coordinator.",
    "delegated": "Session role: delegated worker.",
    "work": "Session role: Work agent.",
    "deck": "Session role: the deck chat,",
}


def _guide(role="work", token=TOKEN):
    """The start of a guide from before the rules had names, as such a chat's log holds it."""
    return f"{GUIDE_OPENING}\n- AgentDeck session token `{token}`.\n{ROLE_LINES[role]}"


def _message(role, text):
    return {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}


def _today(role="work", token=TOKEN):
    return start_block(role, told(role, "codex", token))


def _added(calls):
    """The guides added to the chat's history, each as an instruction message of its own."""
    items = [i for method, p in calls if method == "thread/inject_items" for i in p["items"]]
    assert all((i["type"], i["role"]) == ("message", "developer") for i in items)
    return [i["content"][0]["text"] for i in items]


def _item(payload):
    return {"timestamp": "2026-12-15T16:00:04Z", "type": "response_item", "payload": payload}


def _compacted(*history):
    # Codex keeps the older context beside the new one; only the new one reaches the model.
    old = [_message("developer", _guide())]
    return {
        "timestamp": "2026-12-15T19:22:13Z",
        "type": "compacted",
        "payload": {"message": "", "replacement_history": [*history], "guardian_history": old},
    }


def _rollout(tmp_path: Path, *records) -> Path:
    path = tmp_path / "rollout.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def _server(tmp_path, rollout=None, identity=lambda _thread: (TOKEN, "work")):
    server = CodexAppServer(
        Account("codex:test", "codex", "test", tmp_path),
        persistent_backend=False,
        identity=identity,
        shelf=SHELF,
    )
    server.start = AsyncMock()
    server._owned.add(THREAD)
    server._threads[THREAD] = {"id": THREAD, "path": str(rollout) if rollout else None}
    calls = []

    async def request(method, params, **_kwargs):
        calls.append((method, params))
        return {"turn": {"id": f"turn-{len(calls)}"}} if method == "turn/start" else {}

    server._request = request
    return server, calls


async def _turn(server, calls, text):
    """The text one ordinary turn sends, after which the turn ends."""
    assert (await server.start_turn(THREAD, text, wait=False)).accepted
    server._active_turn.pop(THREAD, None)
    method, params = calls[-1]
    assert method == "turn/start"
    return params["input"][0]["text"]


META = {"type": "session_meta", "payload": {"originator": "agentdeck", "forked_from_id": None}}
START = _item(_message("developer", _guide()))
LOST = _compacted(_message("developer", "You are Codex."), _message("user", "hello"))
NOTICE = relocation_notice("/gone", "/repo")
MOVED = _item(_message("user", wrap_session_guide(NOTICE, wrap_session_guide(_guide(), "go"))))


def _parents(words):
    return _message("user", wrap_session_guide(_guide("primary", "c" * 32), words))


SIDE = {"type": "session_meta", "payload": {**META["payload"], "forked_from_id": "source"}}


def test_an_unreadable_rollout_names_no_role(tmp_path):
    assert started_role(tmp_path / "gone.jsonl") is None


async def test_recovery_at_start_resumes_a_running_thread_with_its_guide(tmp_path):
    rollout = tmp_path / "sessions" / "one.jsonl"
    rollout.parent.mkdir()
    meta = {"type": "session_meta", "payload": {"originator": "agentdeck"}}
    rollout.write_text(json.dumps(meta) + "\n")
    server, _calls = _server(tmp_path)
    thread = {"id": THREAD, "path": str(rollout), "status": {"type": "active"}}
    server._request = AsyncMock(side_effect=[{"data": [thread]}, {"thread": thread}, {"data": []}])

    await server._recover_owned()

    method, params = server._request.await_args_list[1].args
    assert (method, params["developerInstructions"]) == ("thread/resume", _today())


async def _start_side_chat(tmp_path, parent="work", *, refuse_guide=False):
    """A side chat's start; its token is stored under the new chat only afterwards."""
    server, calls = _server(tmp_path, identity=lambda _thread: (None, None))
    copied = _item(_message("developer", _guide(parent)))
    answer, rollout = server._request, _rollout(tmp_path, SIDE, copied)

    async def request(method, params, **kwargs):
        result = await answer(method, params, **kwargs)
        if method == "thread/inject_items" and refuse_guide:
            raise AppServerError(f"bad item: {params}")
        if method == "thread/fork":
            return {"thread": {"id": "side", "path": str(rollout)}}
        return result

    server._request = request
    started = await server.start_thread(
        tmp_path, "what about X?", fork_from=ForkFrom(THREAD, "t1"), session_token="b" * 32
    )
    return server, calls, started


@pytest.mark.parametrize("started", ["delegated", "primary", "work", "deck"])
async def test_a_chat_with_no_saved_role_keeps_the_one_it_started_with(tmp_path, started):
    start = _item(_message("developer", _guide(started)))
    server, calls = _server(
        tmp_path, _rollout(tmp_path, start), identity=lambda _thread: (TOKEN, None)
    )
    await _turn(server, calls, "go on")
    assert calls[0][1]["developerInstructions"] == _today(started)


@pytest.mark.parametrize(
    "records",
    [
        None,  # no such file
        [],
        [META, _item(_message("user", "hello"))],
        [META, *[_item(_message("user", "hello"))] * HEAD_LINES, START],
        [META, LOST],
    ],
)
async def test_a_chat_whose_role_is_not_shown_is_not_given_a_guessed_one(tmp_path, records):
    rollout = tmp_path / "gone.jsonl" if records is None else _rollout(tmp_path, *records)
    server, calls = _server(tmp_path, rollout, identity=lambda _thread: (TOKEN, None))
    assert await _turn(server, calls, "go on") == "go on"
    assert "developerInstructions" not in calls[0][1]


@pytest.mark.parametrize("records", [[SIDE], [SIDE, START]])
async def test_a_side_chat_is_primary_whatever_its_rollout_shows(tmp_path, records):
    server, calls = _server(
        tmp_path, _rollout(tmp_path, *records), identity=lambda _thread: (TOKEN, None)
    )
    await _turn(server, calls, "go on")
    assert calls[0][1]["developerInstructions"] == start_block(
        "primary", told("primary", "codex", TOKEN), copied=True
    )


async def test_an_unreadable_identity_sends_the_turn_and_logs_no_token(tmp_path, caplog):
    def identity(_thread):
        raise OSError(f"disk, token {TOKEN}")

    server, calls = _server(tmp_path, _rollout(tmp_path, START, LOST), identity=identity)
    with caplog.at_level(logging.DEBUG):
        assert await _turn(server, calls, "go on") == "go on"
    assert "developerInstructions" not in calls[0][1]
    assert THREAD in caplog.text and TOKEN not in caplog.text


async def test_an_epic_moved_to_codex_is_resumed_with_the_new_chats_token(tmp_path, monkeypatch):
    """The runtime reads the identity of the Codex leg, not the Claude chat it continues."""
    from agentdeck import runtime as runtime_module

    made = {}

    class Client:
        def __init__(self, account, **kwargs):
            self.account = account
            made.update(kwargs)

        async def start(self):
            pass

        def resume_answers(self):
            pass

    monkeypatch.setattr(runtime_module, "CodexAppServer", Client)
    db = Db(tmp_path / "deck.db")
    db.record_session_token("claude-token", "claude_code:main:source")
    db.record_session_token(TOKEN, f"codex:codex:{THREAD}")
    db.record_session_token("bound-later", f"codex:codex:{THREAD}")
    db.set_session_role(f"codex:codex:{THREAD}", "work")
    runtime = runtime_module.CodexRuntime.__new__(runtime_module.CodexRuntime)
    runtime.accounts = {"codex": Account("codex:codex", "codex", "codex", tmp_path)}
    runtime.clients = {}
    runtime._budget_db = db
    runtime._base_url = runtime._backend_scope = ""
    runtime._usage_cache_dir = tmp_path / "usage"
    runtime._persistent_backend = False
    runtime._shelf = Shelf(tmp_path / "deck.rules")
    runtime._artifact_root = runtime._open_questions_root = tmp_path
    runtime._unload_task = object()
    await runtime.start()

    assert made["identity"](THREAD) == (TOKEN, "work")
    assert made["shelf"] is runtime._shelf, "its chats are told the rules they lack (#6675)"
    assert made["identity"]("unknown") == (None, None)
    # A role that cannot be read is not "no role", which would read as a primary chat.
    with db._lock, db._conn:
        db._conn.execute("DROP TABLE session_roles")
    with pytest.raises(sqlite3.Error):
        made["identity"](THREAD)
    db.close()
