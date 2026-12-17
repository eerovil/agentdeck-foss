"""Switching an open chat to another model in the same chat (#5721)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from test_codex import _line, _message
from test_codex_appserver import HANG_GUARD_S, _server
from test_codex_runtime import _bypass_app
from test_work_ui import NOW, OTHER, UNSTARTED, WORK, _add, _app, _client, _session

from agentdeck.inject import QueuedMessage
from agentdeck.models import (
    SNAPSHOT_CAPABILITIES_KEY,
    SNAPSHOT_MODEL_SWITCH_V1,
    Account,
    Capability,
    InjectResult,
)
from agentdeck.providers import PROVIDERS
from agentdeck.providers._tailcache import TranscriptTailCache
from agentdeck.providers.codex import transcripts
from agentdeck.providers.codex.appserver import (
    MODEL_CHANGED,
    MODEL_UNCONFIRMED,
    MODEL_UNKNOWN,
    AppServerError,
)
from agentdeck.providers.codex.provider import CodexProvider
from agentdeck.providers.codex.web_only import WEB_ONLY_SWITCH_REFUSAL
from agentdeck.web.render import SESSION_FRAGMENTS_BY_NAME, SessionView

ASTRA, SOL = "gpt-6.3-astra", "gpt-6.2-sol"
KEY = "claude_code:test:worker"


def _owned(tmp_path, *, loaded=True, active=None):
    server = _server(tmp_path)
    server.start = AsyncMock()
    server._owned.add("thread-1")
    if loaded:
        server._loaded.add("thread-1")
    if active:
        server._active_turn["thread-1"] = active
    server._request = AsyncMock(return_value={})
    return server


# --- the app-server ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "given", [{"model": SOL, "effort": "medium"}, {"model": SOL}, {"effort": "low"}]
)
async def test_a_switch_is_one_settings_update_with_only_what_was_named(tmp_path, given):
    server = _owned(tmp_path)

    assert (await server.set_model("thread-1", **given)).accepted
    server._request.assert_awaited_once_with(
        "thread/settings/update", {"threadId": "thread-1", **given}
    )


async def test_an_unloaded_chat_is_loaded_before_it_is_switched(tmp_path):
    server = _owned(tmp_path, loaded=False)
    server._request = AsyncMock(side_effect=[{"model": ASTRA}, {}])

    assert (await server.set_model("thread-1", model=SOL, expected_model=ASTRA)).accepted
    assert [item.args[0] for item in server._request.await_args_list] == [
        "thread/resume",
        "thread/settings/update",
    ]
    # The switch is now what the next comparison sees.
    again = await server.set_model("thread-1", model=SOL, expected_model=ASTRA)
    assert (again.accepted, again.reason) == (False, MODEL_CHANGED)
    assert server._request.await_count == 2


async def test_a_chat_whose_model_codex_never_said_is_not_moved(tmp_path):
    server = _owned(tmp_path)

    result = await server.set_model("thread-1", model=SOL, expected_model=ASTRA)

    assert (result.accepted, result.reason) == (False, MODEL_UNKNOWN)
    # Codex says it itself when it was set from elsewhere.
    server._notification(
        "thread/settings/updated",
        {"threadId": "thread-1", "threadSettings": {"model": ASTRA}},
    )
    assert (await server.set_model("thread-1", model=SOL, expected_model=ASTRA)).accepted


@pytest.mark.parametrize(
    ("effort", "error", "sent"),
    [
        ("medium", None, None),
        (None, None, "high"),
        ("medium", {"message": "no"}, "high"),
        ("medium", "unanswered", None),
    ],
    ids=["effort", "model-only", "refused", "unconfirmed"],
)
async def test_a_switch_in_a_turn_answers_at_once_and_outranks_a_waiting_message(
    tmp_path, effort, error, sent
):
    server = _owned(tmp_path, active="turn-old")
    calls = []

    async def request(method, params, **_kwargs):
        calls.append((method, params))
        if error and method == "thread/settings/update":
            failure = AppServerError("no")
            failure.rpc_error = error if isinstance(error, dict) else None
            raise failure
        return {"turn": {"id": "turn-new", "status": "inProgress"}}

    server._request = request
    waiting = asyncio.create_task(server.queue_turn("thread-1", "Next", effort="high"))
    await asyncio.sleep(0)

    switched = await asyncio.wait_for(
        server.set_model("thread-1", model=SOL, effort=effort), timeout=HANG_GUARD_S
    )

    assert switched.accepted is (error is None) and not waiting.done()
    assert switched.write_uncertain is (error == "unanswered")
    assert server.active_turn("thread-1") == "turn-old"
    server._notification(
        "turn/completed",
        {"threadId": "thread-1", "turn": {"id": "turn-old", "status": "completed"}},
    )
    assert (await asyncio.wait_for(waiting, timeout=HANG_GUARD_S)).accepted
    assert [method for method, _ in calls] == ["thread/settings/update", "turn/start"]
    assert calls[1][1].get("effort") == sent


async def test_a_refused_and_an_unanswered_switch_read_differently(tmp_path):
    server = _owned(tmp_path)
    server._saved_models["thread-1"] = ASTRA
    refused = AppServerError("no")
    refused.rpc_error = {"code": -32600, "message": "unknown thread"}
    server._request = AsyncMock(side_effect=[refused, AppServerError("timed out"), {}])

    first = await server.set_model("thread-1", model=SOL)
    second = await server.set_model("thread-1", model=SOL)

    assert (first.accepted, first.reason) == (
        False,
        "Codex refused the switch: unknown thread",
    )
    assert (second.accepted, second.reason) == (False, MODEL_UNCONFIRMED)
    assert (await server.set_model("thread-1", model=SOL, expected_model=ASTRA)).accepted


@pytest.mark.parametrize("step", ["start", "thread/resume"])
async def test_a_chat_that_cannot_be_opened_is_a_refusal_with_nothing_written(tmp_path, step):
    server = _owned(tmp_path, loaded=False)
    broken = AsyncMock(side_effect=AppServerError("timed out"))
    if step == "start":
        server.start = broken
    else:
        server._request = broken

    result = await server.set_model("thread-1", model=SOL, effort="medium")

    assert (result.accepted, result.write_uncertain) == (False, False)
    assert "nothing was switched: timed out" in result.reason
    assert "thread/settings/update" not in [c.args[0] for c in server._request.await_args_list]


async def test_a_chat_the_deck_does_not_own_or_locked_to_the_web_is_refused(tmp_path):
    server = _owned(tmp_path)
    server._web_only_started.add("thread-1")

    locked = await server.set_model("thread-1", model=SOL)
    other = await server.set_model("thread-2", model=SOL)

    assert (locked.accepted, locked.reason) == (False, WEB_ONLY_SWITCH_REFUSAL)
    assert not other.accepted and "does not own" in other.reason
    server._request.assert_not_awaited()


# --- the runtime and the provider --------------------------------------------------------


async def test_the_runtime_switches_a_chat_but_not_a_managed_worker(tmp_path):
    app, client, _previous = _bypass_app(tmp_path)
    client.set_model = AsyncMock(return_value=InjectResult(True))
    host = app.state.codex_workers.host("local")
    body = {"thread_id": "thread-1", "model": SOL, "effort": "medium"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://runtime"
    ) as web:
        done = (await web.post("/accounts/local/model", json=body)).json()
        host.find_key_by_session = lambda thread_id: "worker-1"
        refused = (await web.post("/accounts/local/model", json=body)).json()

    assert done["accepted"] is True
    assert refused["accepted"] is False and "managed worker" in refused["reason"]
    assert client.set_model.await_args_list == [
        call("thread-1", model=SOL, effort="medium", expected_model=None)
    ]
    assert SNAPSHOT_MODEL_SWITCH_V1 in host.snapshot()[SNAPSHOT_CAPABILITIES_KEY]


async def test_a_switch_is_offered_only_where_the_runtime_can_do_it(tmp_path):
    account = Account("codex:test", "codex", "test", tmp_path)
    provider = CodexProvider()
    client = MagicMock()
    client.owns.side_effect = lambda thread_id: thread_id == "thread-1"
    client.active_turn.return_value = None
    client.worker_key.return_value = None
    client.set_model = AsyncMock(return_value=InjectResult(True))
    provider._clients[account.key] = client

    def offered(thread_id="thread-1"):
        return Capability.MODEL_SWITCH in provider._runtime_capabilities(account, thread_id)

    assert offered() and not offered("other")
    client.worker_key.return_value = "worker-1"
    assert not offered()
    client.worker_key.return_value = None
    client.supports.side_effect = lambda marker: marker != SNAPSHOT_MODEL_SWITCH_V1
    assert not offered()

    chosen = {"model": SOL, "effort": None, "expected_model": ASTRA}
    assert (await provider.set_model(account, _session("codex:test:thread-1"), **chosen)).accepted
    client.set_model.assert_awaited_once_with("thread-1", **chosen)
    assert not (await provider.set_model(account, _session("codex:test:other"), **chosen)).accepted


# --- the model the log names -------------------------------------------------------------


def _applied(model):
    return _line(
        "event_msg",
        {"type": "thread_settings_applied", "thread_settings": {"model": model}},
    )


def _rollout(path, *lines, mode="w"):
    with path.open(mode) as handle:
        handle.writelines(json.dumps(line) + "\n" for line in lines)
    return path


def test_the_log_tells_the_running_model_from_the_saved_one(tmp_path):
    path = tmp_path / "rollout.jsonl"
    turn = (_line("turn_context", {"model": ASTRA}), _applied(ASTRA))

    def models():
        meta = transcripts.transcript_meta(path)
        return meta.model, meta.saved_model

    _rollout(path, *turn, _message("assistant", "one"))
    assert models() == (ASTRA, ASTRA)
    _rollout(path, _applied(SOL), mode="a")
    assert models() == (ASTRA, SOL)
    _rollout(path, _line("turn_context", {"model": SOL}), mode="a")
    assert models() == (SOL, SOL)


def test_a_turn_longer_than_the_tail_still_has_its_own_model(tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    filler = _line("response_item", {"type": "function_call_output", "output": "o" * 400_000})
    _rollout(path, _line("turn_context", {"model": ASTRA}), _message("assistant", "one"))
    _rollout(path, _line("turn_context", {"model": SOL}), filler, filler, mode="a")
    assert transcripts.transcript_meta(path).model == SOL

    # A model call's own record names the turn's model when its opening is out of reach.
    used = _line("token_usage_record", {"model": SOL})
    with monkeypatch.context() as patch:
        patch.setattr(transcripts, "objects_backwards", lambda *_a, **_k: iter((used,)))
        assert transcripts.transcript_meta(path).model == SOL

    # Nothing within the scan's reach: unknown, never the model the file opens with.
    monkeypatch.setattr(transcripts, "objects_backwards", lambda *_a, **_k: iter(()))
    meta = transcripts.transcript_meta(path)
    assert (meta.model, meta.saved_model) == (None, None)


def test_each_message_keeps_the_model_of_its_own_turn(tmp_path):
    path = tmp_path / "rollout.jsonl"
    tail = TranscriptTailCache(transcripts.read_events, window_size=50)

    def labels():
        return [(e.text, e.model) for e in tail.read_tail(path).events if e.text]

    _rollout(path, _line("turn_context", {"model": ASTRA}), _message("assistant", "one"))
    assert labels() == [("one", ASTRA)]
    # The rest of the turn is appended in a later read, and a turn opens with no reply yet.
    _rollout(path, _message("assistant", "two"), mode="a")
    _rollout(path, _line("turn_context", {"model": SOL}), mode="a")
    labels()
    _rollout(path, _message("assistant", "three"), mode="a")
    assert labels() == [("one", ASTRA), ("two", ASTRA), ("three", SOL)]


def test_the_chat_page_shows_the_running_model_then_the_saved_one(tmp_path):
    fragment = SESSION_FRAGMENTS_BY_NAME["chat-model"]
    chat = _session(KEY, model=ASTRA, saved_model=ASTRA)

    def view(**fields):
        shown = replace(chat, **fields)
        return SessionView(current=shown, effective=shown)

    seen = {}
    assert fragment.changed(view(lifecycle_active=True), seen)
    assert not fragment.changed(view(lifecycle_active=True, saved_model=SOL), seen)
    assert fragment.changed(view(lifecycle_active=False, saved_model=SOL), seen)
    assert fragment.context(view(saved_model=SOL)) == {"model": SOL}

    app = _app(tmp_path)
    _add(app, KEY, model=ASTRA, saved_model=SOL)
    page = _client(app).get(f"/sessions/{KEY}").text
    chip = page.split('id="session-model"', 1)[1].split("</span>", 1)[0]
    assert 'sse-swap="chat-model"' in chip and SOL in chip


# --- the route and the account page ------------------------------------------------------


@pytest.fixture
def switches(monkeypatch):
    sent = []

    async def set_model(_account, session, *, model, effort, expected_model=None):
        sent.append((session.key, model, effort, expected_model))
        return set_model.answer(session)

    set_model.answer = lambda _session: InjectResult(True)
    monkeypatch.setattr(PROVIDERS["claude_code"], "set_model", set_model)
    monkeypatch.setattr(PROVIDERS["claude_code"], "can_switch_models", True)
    return sent, set_model


def test_the_route_switches_a_chat_and_checks_the_names_first(tmp_path, switches):
    sent, set_model = switches
    app = _app(tmp_path)
    _add(app, KEY, capabilities=frozenset({Capability.MODEL_SWITCH}))
    _add(app, "claude_code:test:fixed")
    waiting = QueuedMessage(1, "later", effort="high")
    under_way = QueuedMessage(2, "now", effort="high", state="running")
    app.state.injector._items[KEY] = [waiting, under_way]
    client = _client(app)

    def post(body, key=KEY):
        return client.post(f"/api/sessions/{key}/model", json=body)

    for wrong in ({}, {"model": "nope"}, {"model": "opus", "effort": "nope"}):
        assert post(wrong).status_code == 422
    other = post({"model": "opus"}, "claude_code:test:fixed")
    assert other.status_code == 409 and "cannot be switched" in other.json()["reason"]
    assert sent == []

    # A refused switch leaves the waiting message as it was sent.
    set_model.answer = lambda _session: InjectResult(False, "Codex refused the switch: no")
    refused = post({"model": "opus", "effort": "medium"})
    assert refused.status_code == 409 and waiting.effort == "high"
    # One that may have landed is newer than the waiting message's effort.
    set_model.answer = lambda _session: InjectResult(False, "?", write_uncertain=True)
    assert post({"model": "opus", "effort": "medium"}).status_code == 409
    assert waiting.effort is None
    waiting.effort = "high"

    set_model.answer = lambda _session: InjectResult(True)
    assert post({"model": "opus"}).json()["accepted"] is True and waiting.effort == "high"
    assert post({"model": "opus", "effort": "medium"}).status_code == 200
    assert (waiting.effort, under_way.effort) == (None, "high")
    assert sent[-1] == (KEY, "opus", "medium", None)


def _records(app, states):
    app.state.issues.cached_issues = lambda refs: {
        (repository, number): {"state": states[number]}
        for repository, number in refs
        if number in states
    }


def test_the_account_page_moves_only_open_works_own_chats(tmp_path, switches):
    sent, set_model = switches
    app = _app(tmp_path)
    _records(app, {WORK.number: "open", OTHER.number: "closed"})
    chat = {
        "capabilities": frozenset({Capability.MODEL_SWITCH}),
        "model": "fable",
        "owned_role": "work",
    }
    _add(app, KEY, WORK, **chat, last_activity=NOW - timedelta(hours=2))
    # A newer side chat of the same Work, a closed Work's chat, one whose issue was never
    # read, one already switched inside a turn, and a chat with no Work.
    _add(app, "claude_code:test:side", WORK, **{**chat, "owned_role": None})
    _add(app, "claude_code:test:closed", OTHER, **chat)
    _add(app, "claude_code:test:unread", UNSTARTED, **chat)
    _add(app, "claude_code:test:loose", **chat)
    # An open Work's chat that cannot be switched is not counted in the offer.
    fixed = replace(UNSTARTED, number=2999)
    _records(app, {WORK.number: "open", OTHER.number: "closed", fixed.number: "open"})
    _add(app, "claude_code:test:fixed", fixed, model="fable", owned_role="work")
    client = _client(app)
    url = "/accounts/claude_code%3Atest/new-chat-defaults"

    page = client.get("/accounts/claude_code%3Atest").text
    assert "Move the 1 on Fable" in page and "1 open Work chat not offered to move" in page

    for wrong in ({"model": ""}, {"model": "nope"}):
        assert client.post(url, data={**wrong, "move_from": "fable"}).status_code == 422
    assert app.state.db.load_account_new_chat_defaults("claude_code:test") == {}
    assert "Moved" not in client.post(url, data={"model": "opus", "move_from": ""}).text
    assert sent == []

    said = client.post(url, data={"model": "opus", "effort": "", "move_from": "fable"}).text
    assert sent == [(KEY, "opus", None, "fable")]
    assert "Saved for New chat. Moved 1 open Work chat. 1 not moved" in said
    assert "cannot be switched here" in said and "1 left alone" in said

    set_model.answer = lambda _session: InjectResult(False, "this chat already runs on another")
    said = client.post(url, data={"model": "opus", "move_from": "fable"}).text
    assert "Moved 0 open Work chats. 2 not moved" in said and "already runs on another" in said

    # It may have landed, so it is not called "not moved".
    set_model.answer = lambda _session: InjectResult(False, "no answer", write_uncertain=True)
    said = client.post(url, data={"model": "opus", "move_from": "fable"}).text
    assert "Moved 0 open Work chats. 1 not moved" in said and "1 may have moved" in said

    # Its saved model is the new one, though the running turn is still on the old.
    sent.clear()
    _add(app, KEY, WORK, **chat, saved_model="opus")
    client.post(url, data={"model": "opus", "move_from": "fable"})
    assert sent == []


def test_every_chat_working_on_an_open_work_is_moved(tmp_path, switches):
    sent, _set_model = switches
    app = _app(tmp_path)
    _records(app, {WORK.number: "open"})
    chat = {
        "capabilities": frozenset({Capability.MODEL_SWITCH}),
        "model": "fable",
        "owned_role": "work",
    }
    _add(app, KEY, WORK, **chat, last_activity=NOW - timedelta(hours=2))
    _add(app, "claude_code:test:newer", WORK, **chat)

    _client(app).post(
        "/accounts/claude_code%3Atest/new-chat-defaults",
        data={"model": "opus", "move_from": "fable"},
    )

    assert {key for key, *_ in sent} == {KEY, "claude_code:test:newer"}


@pytest.mark.parametrize("capabilities", [{Capability.MODEL_SWITCH}, set()])
def test_chats_nothing_is_known_of_are_named_even_when_none_can_move(
    tmp_path, switches, monkeypatch, capabilities
):
    app = _app(tmp_path)
    # An older runtime offers no switch at all; the chats are still named.
    chat = {"capabilities": frozenset(capabilities), "owned_role": "work"}
    _add(app, KEY, WORK, **chat, model="fable")
    _records(app, {OTHER.number: "open"})
    _add(app, "claude_code:test:unread", OTHER, **chat, model=None)

    page = _client(app).get("/accounts/claude_code%3Atest").text

    assert 'name="move_from"' not in page
    assert "2 open Work chats not offered to move" in page

    # A provider that never switches models says nothing about moving.
    monkeypatch.setattr(PROVIDERS["claude_code"], "can_switch_models", False)
    assert "not offered to move" not in _client(app).get("/accounts/claude_code%3Atest").text


def test_a_chat_that_changes_while_others_move_is_left_alone(tmp_path, switches):
    sent, set_model = switches
    app = _app(tmp_path)
    _records(app, {WORK.number: "open", OTHER.number: "open"})
    chat = {
        "capabilities": frozenset({Capability.MODEL_SWITCH}),
        "model": "fable",
        "owned_role": "work",
    }
    keys = {_add(app, KEY, WORK, **chat), _add(app, "claude_code:test:second", OTHER, **chat)}

    def close_the_rest(_session):
        _records(app, {WORK.number: "closed", OTHER.number: "closed"})
        return InjectResult(True)

    set_model.answer = close_the_rest
    said = (
        _client(app)
        .post(
            "/accounts/claude_code%3Atest/new-chat-defaults",
            data={"model": "opus", "move_from": "fable"},
        )
        .text
    )

    assert len(sent) == 1 and sent[0][0] in keys
    assert "Moved 1 open Work chat. 1 not moved" in said and "changed meanwhile" in said
