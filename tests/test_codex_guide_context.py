"""A Codex chat holds its own AgentDeck guide, and so its session token (#5703, #5709)."""

import json
import logging
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agentdeck.db import Db
from agentdeck.models import Account
from agentdeck.providers.base import ForkFrom
from agentdeck.providers.codex.appserver import AppServerError, CodexAppServer
from agentdeck.providers.codex.guide_context import HEAD_LINES, context_lost_guide, started_role
from agentdeck.providers.codex.transcripts import _is_internal_system
from agentdeck.providers.instructions import (
    GUIDE_OPENING,
    OWN_GUIDE_NOTICE,
    agentdeck_session_instructions,
    relocation_notice,
    wrap_session_guide,
)
from agentdeck.rule_shelf import Shelf

TOKEN = "0123456789abcdef0123456789abcdef"
THREAD = "thread-1"


def _guide(role="work", token=TOKEN):
    return agentdeck_session_instructions(role=role, provider="codex", session_token=token)


def _message(role, text):
    return {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}


def _own(guide):
    return f"{guide}\n\n{OWN_GUIDE_NOTICE}"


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
KEPT = _compacted(_message("developer", _guide()), _message("user", "hello"))
RESTATED = _item(_message("user", wrap_session_guide(_guide(), "next")))
NOTICE = relocation_notice("/gone", "/repo")
MOVED = _item(_message("user", wrap_session_guide(NOTICE, wrap_session_guide(_guide(), "go"))))
MOVED_ONLY = _item(_message("user", wrap_session_guide(NOTICE, f'Why "{GUIDE_OPENING}"?')))
QUOTED = _item({"type": "custom_tool_call_output", "output": f"grep: {GUIDE_OPENING}"})
TOLD = _item(_message("developer", _own(_guide("primary"))))
KEPT_OWN = _compacted(_message("developer", _own(_guide("primary"))))
# Side chats made before #5709: their own guide does not say it replaces another.
OLD_OWN = _message("developer", _guide("primary"))
KEPT_OLD_OWN = _compacted(OLD_OWN)
REFRESHED = _item(_message("user", wrap_session_guide(_guide("primary"), "next")))


def _parents(words):
    return _message("user", wrap_session_guide(_guide("primary", "c" * 32), words))


def _told(words):
    return _item(_message("user", wrap_session_guide(_guide("primary"), words)))


PARENTS = _parents("a question")
KEPT_PARENT = _compacted(PARENTS)
KEPT_PARENT_AND_OWN = _compacted(PARENTS, _message("developer", _own(_guide("primary"))))
SIDE = {"type": "session_meta", "payload": {**META["payload"], "forked_from_id": "source"}}
ASKED_ABOUT = _item(_message("user", f'Why does it say "{GUIDE_OPENING}"?'))


@pytest.mark.parametrize(
    ("records", "lost"),
    [
        ([START], False),
        ([START, LOST], True),
        ([START, KEPT], False),
        ([START, KEPT, LOST], True),
        ([START, LOST, KEPT], False),
        ([START, LOST, RESTATED], False),
        ([START, LOST, RESTATED, LOST], True),
        # Told behind a relocation notice, in a block of its own.
        ([START, LOST, MOVED], False),
        ([START, LOST, MOVED_ONLY], True),
        # A text that only quotes the guide gives the model no guide.
        ([START, LOST, QUOTED, ASKED_ABOUT], True),
        ([START, {"type": "compacted", "payload": {"message": "no history"}}], False),
        # A side chat's file leaves its copied history out, the parent's guide included.
        ([SIDE, _item(_message("user", "hello"))], True),
        ([SIDE, TOLD], False),
        ([SIDE, KEPT_OWN], False),
        # The parent's, kept because it stood in a person's message.
        ([SIDE, TOLD, KEPT_PARENT], True),
        ([SIDE, TOLD, KEPT_PARENT_AND_OWN], False),
        # Put back by a compaction before #5709: not told a second time.
        ([SIDE, KEPT_OLD_OWN], False),
        ([SIDE, KEPT_OLD_OWN, KEPT_OLD_OWN], False),
        ([SIDE, LOST, REFRESHED], False),
        # Unmarked beside the parent's, nothing says which of the two counts.
        ([SIDE, REFRESHED], True),
        ([SIDE, _compacted(PARENTS, OLD_OWN)], True),
        # Its own token with its parent's role.
        ([SIDE, KEPT], True),
        ([SIDE, TOLD, LOST], True),
        ([SIDE, LOST, TOLD], False),
        # Should Codex ever write the parent's guide into it, that one is not its own.
        ([SIDE, START], True),
    ],
)
def test_a_rollout_says_whether_the_last_compaction_kept_the_guide(tmp_path, records, lost):
    assert context_lost_guide(_rollout(tmp_path, *records), TOKEN) is lost


@pytest.mark.parametrize(
    ("token", "records", "lost"),
    [
        # The person's words after the parent's guide are no part of that guide.
        (TOKEN, [SIDE, _compacted(_parents(f"is {TOKEN} my token?"))], True),
        (TOKEN, [SIDE, _compacted(_parents(f"AgentDeck session token `{TOKEN}`"))], True),
        (TOKEN, [SIDE, _compacted(_parents(_own(f"AgentDeck session token `{TOKEN}`")))], True),
        # Nor do they make the chat's own guide say it replaces one, or change its role.
        (TOKEN, [SIDE, _told(OWN_GUIDE_NOTICE)], True),
        (TOKEN, [SIDE, LOST, _told("Why 'Session role: Work agent.'?")], False),
        # With no saved token, a guide that names one is another chat's.
        (None, [SIDE, TOLD], True),
        (None, [SIDE, KEPT_OWN], True),
        (None, [SIDE, _compacted(_message("developer", _own(_guide("primary", None))))], False),
    ],
)
def test_only_the_guide_itself_says_whose_it_is(tmp_path, token, records, lost):
    assert context_lost_guide(_rollout(tmp_path, *records), token) is lost


def test_an_unreadable_rollout_repeats_no_guide(tmp_path):
    assert context_lost_guide(tmp_path / "gone.jsonl", TOKEN) is None
    assert started_role(tmp_path / "gone.jsonl") is None


async def test_a_reloaded_thread_is_resumed_with_its_own_guide_and_token(tmp_path):
    server, calls = _server(tmp_path, _rollout(tmp_path, START))

    assert await _turn(server, calls, "go on") == "go on", "it still holds the guide"

    method, params = calls[0]
    assert (method, params["developerInstructions"]) == ("thread/resume", _own(_guide()))
    assert f"session token\n  `{TOKEN}`" in params["developerInstructions"]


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
    assert (method, params["developerInstructions"]) == ("thread/resume", _own(_guide()))


async def test_a_thread_that_lost_its_guide_is_told_it_once(tmp_path):
    server, calls = _server(tmp_path, _rollout(tmp_path, START, LOST))

    assert await _turn(server, calls, "which option fits?") == "which option fits?"
    # The guide is there before the model reads the message.
    assert [m for m, _ in calls] == ["thread/resume", "thread/inject_items", "turn/start"]
    assert _added(calls) == [_own(_guide())]
    await _turn(server, calls, "and then?")
    assert len(_added(calls)) == 1

    # A compaction that drops it again is noticed at the next turn.
    compaction = {"threadId": THREAD, "item": {"type": "contextCompaction", "id": "c"}}
    server._notification("item/completed", compaction)
    await _turn(server, calls, "again")
    assert _added(calls) == [_own(_guide())] * 2


async def test_a_guide_codex_refuses_holds_no_turn_back_and_is_tried_again(tmp_path, caplog):
    server, calls = _server(tmp_path, _rollout(tmp_path, START, LOST))
    answer = server._request

    async def refuse(method, params, **kwargs):
        if method == "thread/inject_items":
            raise AppServerError(f"bad item: {params}")
        return await answer(method, params, **kwargs)

    server._request = refuse
    with caplog.at_level(logging.DEBUG):
        assert await _turn(server, calls, "one") == "one"
    assert THREAD in caplog.text and TOKEN not in caplog.text
    server._request = answer
    await _turn(server, calls, "two")
    assert _added(calls) == [_own(_guide())]


async def test_a_message_that_carries_the_guide_is_not_given_it_twice(tmp_path):
    server, calls = _server(tmp_path, _rollout(tmp_path, START, LOST))
    refresh = wrap_session_guide(_guide(), "go")
    assert await _turn(server, calls, refresh) == refresh
    assert _added(calls) == []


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


@pytest.mark.parametrize("parent", ["work", "primary"])
async def test_a_new_side_chat_holds_its_own_guide_before_its_first_message(tmp_path, parent):
    server, calls, started = await _start_side_chat(tmp_path, parent)

    assert started.accepted
    assert [m for m, _ in calls] == ["thread/fork", "thread/inject_items", "turn/start"]
    own = _guide("primary", "b" * 32)
    assert calls[0][1]["developerInstructions"] == _own(own), "what a compaction puts back"
    assert calls[1][1]["threadId"] == "side", "the parent is left alone"
    assert _added(calls) == [_own(own)]
    assert "the token and role above replace them" in _added(calls)[0]
    assert TOKEN not in json.dumps(calls)
    assert _is_internal_system(_added(calls)[0], native_role="developer"), "the page hides it"
    assert calls[2][1]["input"][0]["text"] == "what about X?"

    server._active_turn.clear()
    assert (await server.start_turn("side", "more", wait=False)).accepted
    assert len(_added(calls)) == 1


async def test_a_side_chat_whose_guide_codex_refuses_does_not_start(tmp_path, caplog):
    with caplog.at_level(logging.DEBUG):
        server, calls, started = await _start_side_chat(tmp_path, refuse_guide=True)
    assert not started.accepted and started.reason.startswith("Codex could not make the side chat")
    assert [m for m, _ in calls] == ["thread/fork", "thread/inject_items"], "no message was sent"
    assert "b" * 32 not in started.reason + caplog.text
    assert not server.owns("side")


@pytest.mark.parametrize("parent", ["work", "primary"])
async def test_a_side_chat_made_before_the_fix_is_told_at_its_next_turn(tmp_path, parent):
    rollout = _rollout(tmp_path, SIDE, _item(_message("developer", _guide(parent))))
    server, calls = _server(tmp_path, rollout, identity=lambda _thread: (TOKEN, None))
    assert await _turn(server, calls, "go on") == "go on"
    await _turn(server, calls, "more")
    assert _added(calls) == [_own(_guide("primary"))]


@pytest.mark.parametrize(("token", "told"), [(TOKEN, 0), ("d" * 32, 1)])
async def test_a_compacted_older_side_chat_is_told_only_a_guide_that_is_not_its_own(
    tmp_path, token, told
):
    rollout = _rollout(tmp_path, SIDE, KEPT_OLD_OWN)
    server, calls = _server(tmp_path, rollout, identity=lambda _thread: (token, "primary"))
    await _turn(server, calls, "go on")
    await _turn(server, calls, "more")
    assert len(_added(calls)) == told


@pytest.mark.parametrize("started", ["delegated", "primary", "work", "deck"])
async def test_a_chat_with_no_saved_role_keeps_the_one_it_started_with(tmp_path, started):
    start = _item(_message("developer", _guide(started)))
    server, calls = _server(
        tmp_path, _rollout(tmp_path, start), identity=lambda _thread: (TOKEN, None)
    )
    await _turn(server, calls, "go on")
    assert calls[0][1]["developerInstructions"] == _own(_guide(started))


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
    assert calls[0][1]["developerInstructions"] == _own(_guide("primary"))


async def test_a_rollout_that_could_not_be_read_is_read_again(tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    server, calls = _server(tmp_path, rollout)
    assert await _turn(server, calls, "one") == "one"
    _rollout(tmp_path, START, LOST)
    await _turn(server, calls, "two")
    assert _added(calls) == [_own(_guide())]


async def test_a_relocated_chats_refresh_is_not_given_the_guide_twice(tmp_path, monkeypatch):
    server, calls = _server(tmp_path, _rollout(tmp_path, START, LOST))
    monkeypatch.setattr(server, "_relocation", lambda _thread: ("/gone", str(tmp_path)))
    told = await _turn(server, calls, wrap_session_guide(_guide(), "go"))
    assert told.count(GUIDE_OPENING) == 1 and _added(calls) == []


async def test_a_chat_with_no_stored_token_gets_the_guide_without_an_identity(tmp_path):
    server, calls = _server(
        tmp_path, _rollout(tmp_path, START, LOST), identity=lambda _thread: (None, "work")
    )
    await _turn(server, calls, "go on")
    (told,) = _added(calls)
    assert told == _own(_guide(token=None))
    assert "Your own session key: this chat was started" not in told
    assert TOKEN not in json.dumps(calls)


async def test_an_unreadable_identity_sends_the_turn_and_logs_no_token(tmp_path, caplog):
    def identity(_thread):
        raise OSError(f"disk, token {TOKEN}")

    server, calls = _server(tmp_path, _rollout(tmp_path, START, LOST), identity=identity)
    with caplog.at_level(logging.DEBUG):
        assert await _turn(server, calls, "go on") == "go on"
    assert "developerInstructions" not in calls[0][1]
    assert THREAD in caplog.text and TOKEN not in caplog.text

    # It is told as soon as its identity can be read.
    server._identity = lambda _thread: (TOKEN, "work")
    await _turn(server, calls, "now")
    assert _added(calls) == [_own(_guide())]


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
