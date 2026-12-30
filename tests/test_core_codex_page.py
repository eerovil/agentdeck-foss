"""What a person does with a Codex chat besides writing to it, on the new core (#6694)."""

from __future__ import annotations

import asyncio
import os
from functools import partial

import pytest
from test_core import ACCOUNT, deck, until  # noqa: F401 -- ``deck`` is a fixture
from test_core_crashes import CODEX, codex, wake_ups  # noqa: F401 -- ``codex`` is a fixture
from test_core_door import PIXEL, reserve, web_tables, with_leg

from agentdeck.action_context import client_action_context
from agentdeck.config import InjectConfig
from agentdeck.core import asking
from agentdeck.core.codex_chats import CodexChats
from agentdeck.core.records import NOT_KNOWN, NOT_SENT, READ
from agentdeck.core.runner import Runner
from agentdeck.models import Account, ForkFrom, Session, SessionStatus
from agentdeck.providers import PROVIDERS
from agentdeck.runtime_socket import runner_socket_path
from agentdeck.web.core_page import CoreCodex, CoreMessages

SETTINGS = {"approvalPolicy": "untrusted", "sandbox": {"type": "readOnly"}}


@pytest.fixture
def client(deck, codex, monkeypatch):  # noqa: F811
    """The web part's connection to a Codex account whose chat has just begun a turn."""
    monkeypatch.setenv("AGENTDECK_CODEX_SOCKET", f"{os.environ['XDG_RUNTIME_DIR']}/deck/today.sock")
    monkeypatch.setattr("test_core.Runner", partial(Runner, link=asking.serve))
    web_tables(deck)
    answer = codex._answer

    def answers(socket, method, params):
        if method in ("thread/start", "thread/fork"):
            name = codex.next.pop(0)
            return {"thread": codex.thread(name)} | SETTINGS if name else {}
        more = {"thread/resume": SETTINGS, "config/read": {"config": {}}}.get(method, {})
        return answer(socket, method, params) | more

    codex._answer = answers
    deck.start()
    until(runner_socket_path().exists)
    changed = []
    with asyncio.Runner() as runner:
        made = CoreCodex(
            deck.door, Account(CODEX, "codex", "main", codex.root), on_change=changed.append
        )
        made.run, made.changed = runner.run, changed
        assert made.run(made.queue_turn("t1", "start")).accepted
        until(lambda: deck.door.chat("c1").working)
        made.run(made.start())
        yield made
        made.run(made.stop())


def test_b6_a_codex_question_is_shown_and_its_answer_goes_through_the_door(deck, codex, client):  # noqa: F811
    assert client.owns("t1") and client.active_turn("t1") and client.interaction("t1") is None
    codex.do(codex.tell_request(codex.ask("t1")))
    until(lambda: deck.door.chat("c1").question)
    assert client.run(client.refresh()) == {"t1"} and client.changed[-1] == "t1"
    asked = client.interaction("t1")
    assert asked.questions[0].prompt == "Which?" and client.pending_ids("t1") == {asked.id}
    said = {"answers": {"q": ["this"]}}
    assert client.run(client.answer("t1", asked.id, **said)).accepted
    until(lambda: deck.door.chat("c1").question is None)
    client.run(client.refresh())
    assert client.interaction("t1") is None and client.pending_ids("t1") == set()
    assert not client.run(client.answer("t1", asked.id, **said)).accepted, "asked no more"
    kinds = deck.door.saver.read("SELECT kind, state FROM core_sends ORDER BY number LIMIT 2")
    assert kinds == [("message", READ), ("answer", READ)]


def test_b7_a_person_stops_the_codex_turn_they_see_and_nothing_wakes_the_chat(deck, codex, client):  # noqa: F811
    seen = dict(client._state["t1"])
    client._state["t1"]["active_turn"] = "1.5"
    refused = client.run(client.interrupt("t1"))
    assert not refused.accepted and "moved on" in refused.reason
    client._state["t1"] = seen
    assert client.run(client.interrupt("t1")).accepted
    assert codex.count("turn/interrupt") == 1
    codex.do(codex.tell("turn/completed", codex.end("t1", "interrupted")))
    until(lambda: deck.door.chat("c1").working is False)
    assert deck.door.saver.read("SELECT stopped_by_person FROM core_chats") == [(1,)]
    assert client.run(client.wait_for_thread("t1")).accepted
    assert client.active_turn("t1") is None and wake_ups(deck) == []


def test_b7_codex_permissions_are_kept_with_what_switching_off_puts_back(deck, codex, client):  # noqa: F811
    def told():
        return [params for name, params in codex.sent if name == "thread/settings/update"]

    ask, bypass = client.set_permission_prompts, client.set_bypass_permissions
    assert client.run(ask("t1", True)).accepted and client.permission_prompts_allowed("t1")
    assert client.run(ask("t1", False)).accepted and not client.permission_prompts_allowed("t1")
    assert told()[1]["approvalPolicy"] == "untrusted"
    assert client.run(bypass("t1", True)).accepted and client.bypass_permissions_on("t1")
    assert client.run(bypass("t1", True)).accepted and len(told()) == 3, "it is on already"
    refused = client.run(ask("t1", True))
    assert not refused.accepted and "Bypass" in refused.reason
    # Another runner puts back the same settings, for it has them from the database.
    client.run(client.stop())  # a runner that ends closes this; here it lives in the test's process
    deck.stop()
    deck.start()
    until(lambda: deck.door.saver.read("SELECT 1 FROM core_joined"))
    until(runner_socket_path().exists)
    assert client.run(bypass("t1", False)).accepted and not client.bypass_permissions_on("t1")
    assert told()[-1]["approvalPolicy"] == "untrusted"
    assert told()[-1]["sandboxPolicy"] == SETTINGS["sandbox"]
    assert client.run(client.set_model("t1", model="gpt-6", effort=None)).accepted
    assert told()[-1] == {"threadId": "t1", "model": "gpt-6"}


def test_b1_the_page_starts_a_codex_chat_once(deck, codex, client, tmp_path):  # noqa: F811
    codex.turns["t2"] = []
    codex.next = ["t2"]
    picture = tmp_path / "a.png"
    picture.write_bytes(PIXEL)
    ask = {"images": [picture], "model": "gpt-6", "effort": "high", "role": "primary"}

    async def begin():
        with client_action_context("press-new"):
            return await client.start_thread(tmp_path, "begin", session_token="token-2", **ask)

    made = client.run(begin())
    assert made.accepted and made.session_id == "t2", made.reason
    assert client.run(begin()) == made, "the same press again"
    assert codex.count("thread/start") == 1 and codex.got() == ["start", "begin"]
    turn = [params for name, params in codex.sent if name == "turn/start"][-1]
    assert turn["effort"] == "high" and [part["type"] for part in turn["input"]] == [
        "text",
        "localImage",
    ]
    chat = deck.door.chat(deck.door.chat_of_session(f"{CODEX}:t2"))
    kept = (chat.worker_key, chat.token, chat.folder, chat.model, chat.role, chat.working)
    assert kept == ("t2", "token-2", str(tmp_path), "gpt-6", "primary", True)
    assert client.role("t2") == "primary" and client.active_turn("t2")
    deck.becomes("press-new", READ)
    # The next message joins it, and a picture is not left out there either.
    assert client.run(client.steer("t2", "more", images=[picture])).accepted
    joined = [params for name, params in codex.sent if name == "turn/steer"][-1]
    assert [part["type"] for part in joined["input"]] == ["text", "localImage"]


def test_b1_a_side_chat_and_a_web_only_chat_of_codex(deck, codex, client, tmp_path):  # noqa: F811
    codex.turns |= {"t2": [], "t3": []}
    codex.next = ["t2", "t3"]
    made = client.run(client.start_thread(tmp_path, "aside", fork_from=ForkFrom("t1", "turn-1")))
    assert made.accepted, made.reason
    (forked,) = [params for name, params in codex.sent if name == "thread/fork"]
    assert (forked["threadId"], forked["lastTurnId"]) == ("t1", "turn-1")
    side = deck.door.chat_of_session(f"{CODEX}:t2")
    assert side != "c1" and deck.door.moves(side)[-1][-1] == "side chat"
    empty = tmp_path / "empty"
    empty.mkdir()
    looked = client.run(client.start_thread(empty, "look", web_only=True))
    assert looked.accepted, looked.reason
    assert deck.door.saver.read("SELECT session_key FROM session_web_only") == [(f"{CODEX}:t3",)]
    assert not client.run(client.queue_turn("t3", "more")).accepted, "it gets one turn"


@pytest.mark.parametrize("said", [False, True])
def test_b1_a_codex_start_that_a_crash_cut_is_never_done_again(
    deck,  # noqa: F811
    codex,  # noqa: F811
    client,
    monkeypatch,
    tmp_path,
    said,
):
    """Cut before the first message, nothing was said; after it, the chat's log proves it."""
    codex.turns["t2"] = []
    codex.next = ["t2"]
    give, gone = CodexChats.deliver, []

    async def cut(host, *args, **also):
        if said:
            await give(host, *args, **also)
        gone.append(True)
        await asyncio.Event().wait()

    monkeypatch.setattr(CodexChats, "deliver", cut)
    ask = {"account": CODEX, "worker_key": "s2", "sender": "person", "text": "begin"}
    deck.door.start("s2", **ask, cwd=str(tmp_path), role="primary", delegated=False)
    until(lambda: gone)
    client.run(client.stop())
    deck.stop()
    monkeypatch.setattr(CodexChats, "deliver", give)
    if said:
        previous = codex._answer

        def omitted(socket, method, params):
            if method == "thread/list":
                return {"data": [codex.thread("t1")]}
            return previous(socket, method, params)

        codex._answer = omitted
    deck.start()
    until(lambda: deck.state("s2") not in ("waiting", "handing over"))
    if said:
        deck.becomes("s2", READ)
        assert deck.door.chat_of_session(f"{CODEX}:t2")
    else:
        assert deck.state("s2") in (NOT_KNOWN, NOT_SENT)
    # A chat left out of Codex's list may also get a wake-up it did not need (new-core.md).
    assert codex.got()[:2] == ["start", *(["begin"] if said else [])]
    assert codex.got().count("begin") == int(said)
    assert codex.count("thread/start") == 1


def test_b2_a_claude_chat_moves_to_codex_and_stays_one_chat(deck, codex, client, tmp_path):  # noqa: F811
    deck.chat("c2")
    with_leg(deck, "c2", f"{ACCOUNT}:s-c2")
    reserve(deck, "token-3", f"{ACCOUNT}:s-c2")
    codex.turns["t2"] = []
    codex.next = ["t2"]
    made = client.run(client.start_thread(tmp_path, "go on", session_token="token-3"))
    assert made.accepted, made.reason
    chat = deck.door.chat("c2")
    assert (chat.account, chat.session, chat.token) == (CODEX, "t2", "token-3")
    deck.send("m2", "and more", chat="c2")
    deck.becomes("m2", READ)
    assert codex.got()[-1] == "and more"


def test_b1_a_start_that_codex_refuses_makes_no_chat(deck, codex, client, tmp_path):  # noqa: F811
    codex.next = [None]
    refused = client.run(client.start_thread(tmp_path, "begin"))
    assert not refused.accepted and "did not return" in refused.reason
    assert len(deck.door.chats()) == 1 and codex.got() == ["start"]
    assert not client.run(client.steer("t-other", "more")).accepted


def test_a_message_with_another_effort_changes_a_codex_chat_in_place(deck, codex, client):  # noqa: F811
    provider, account = PROVIDERS["codex"], client.account
    page = CoreMessages(deck.door, lambda _key: "c1", InjectConfig(enabled=True))
    session = Session(f"{CODEX}:t1", CODEX, "t1", SessionStatus.LIVE)
    provider._clients[CODEX] = client
    try:
        say = partial(page.start, account, session, provider, effort="high")
        assert client.run(say("think", client_action_id="m2")).accepted
    finally:
        del provider._clients[CODEX]
    deck.becomes("m2", READ)
    changed = [params for name, params in codex.sent if name == "thread/settings/update"]
    assert changed == [{"threadId": "t1", "effort": "high"}]


def test_private_box_bypasses_the_queue_and_codex_log(deck, codex, client, monkeypatch, caplog):  # noqa: F811
    import secrets

    from agentdeck.core.door import Refused
    from agentdeck.session_secrets import IssuedSecret, SessionSecretStore

    value = secrets.token_hex()
    store = SessionSecretStore()

    async def issue(path, **fields):
        assert fields["one_shot"]
        issued = store.register(**fields)
        assert not issued.fingerprint
        return IssuedSecret(ticket=issued.ticket, name=issued.name)

    monkeypatch.setattr(asking, "issue_runtime_secret", issue)
    request = codex.ask("t1")
    questions = request["params"]["questions"]
    questions[0]["isSecret"] = True
    questions.append(dict(questions[0], id="other", isSecret=False))
    codex.do(codex.tell_request(request))
    until(lambda: deck.door.chat("c1").question)
    client.run(client.refresh())
    box = client.interaction("t1")
    answers = {"q": [value], "other": ["yes"]}
    with pytest.raises(Refused):
        deck.door.answer(
            "private", chat="c1", sender="person", question=box.id, answers=answers, decision=None
        )

    import httpx

    for error in (httpx.ConnectError, httpx.ReadError):
        attempts = []

        async def broken(*args, attempts=attempts, error=error, **kwargs):
            attempts.append(1)
            raise error("runner unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(client._http, "post", broken)
            failed = client.run(client.answer("t1", box.id, answers=answers))
            assert not failed.accepted and failed.write_uncertain == (error is httpx.ReadError)
            assert attempts == [1]

    async def press():
        return await asyncio.gather(
            *(client.answer("t1", box.id, answers=answers) for _ in range(2))
        )

    assert sum(r.accepted for r in client.run(press())) == 1
    until(lambda: codex.answers)
    (reply,) = codex.answers
    sent = reply["result"]["answers"]
    assert sent["other"]["answers"] == ["yes"]
    ticket = sent["q"]["answers"][0].split("secret-run ")[1].split()[0]
    assert store.claim(ticket).value == value and store.claim(ticket) is None
    client.run(client.refresh())
    assert not client.run(client.answer("t1", box.id, answers=answers)).accepted
    assert not deck.door.saver.read("SELECT id FROM core_sends WHERE kind='answer'")
    db = deck.door.database
    assert db.is_file()
    for path in db.parent.glob(db.name + "*"):
        if path.is_file():
            assert value.encode() not in path.read_bytes()
    assert value not in caplog.text and value not in str(reply)
