"""What the new core does after each kind of crash (#6693); names follow Acceptance v1 there.

Claude is ``fake_claude_cli.py`` under a real holder, and Codex is the ``Service`` of
``test_codex_service``, on a socket and an event loop of its own, so both outlive the runner.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_codex_service import Service
from test_core import ACCOUNT, Deck, Killed, deck, until  # noqa: F401  (deck is a fixture)
from test_core_door import reserve, start, web_tables, with_leg
from test_rules_told import Rules

from agentdeck import worker_limits
from agentdeck.agent_guide.publish import publish
from agentdeck.core import codex_chats, records, runner, waking
from agentdeck.core.codex_chats import CodexChats
from agentdeck.core.connect import ClaudeChats
from agentdeck.core.records import CANCELLED, NOT_KNOWN, NOT_SENT, READ, TAKEN, WAITING
from agentdeck.models import Account
from agentdeck.providers.claude_code.held import kill_holder
from agentdeck.providers.claude_code.worker import ClaudeWorkerHost
from agentdeck.providers.codex import appserver
from agentdeck.providers.codex.appserver import AppServerError, CodexAppServer
from agentdeck.providers.codex.service_socket import connect as connect_service
from agentdeck.restart_nudge import RestartNudgeRegistry
from agentdeck.rule_shelf import Shelf
from agentdeck.saving import Statement, Step
from agentdeck.worker_limits import EXIT_MEMORY_CAP, MEMORY_ADVICE, RESULT_OOM_KILL

CODEX = "codex:main"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(runner, "TRY_AGAIN_APART_S", 0.01)
    monkeypatch.setattr(runner, "JOIN_AGAIN_FIRST_S", 0.01)


def works(deck, send_id="m1", text="the job", chat="c1"):  # noqa: F811
    """The chat works, and does not end before its ``go`` is there. Returns its folder."""
    folder = deck.folder / chat
    (folder / "go").unlink(missing_ok=True)
    deck.send(send_id, text, chat)
    deck.becomes(send_id, READ)
    until(lambda: deck.door.chat(chat).working)
    return folder


def rests(deck, chat="c1"):  # noqa: F811
    (deck.folder / chat / "go").touch()
    until(lambda: deck.door.chat(chat).working is False, "rests")


def wake_ups(deck, chat="c1"):  # noqa: F811
    return records.sends(deck.door.saver, "kind = 'wake-up' AND chat = ? ORDER BY number", (chat,))


def woken(deck, count=1, chat="c1") -> str:  # noqa: F811
    """Wait until the last of so many wake-ups is read. Returns its words."""
    until(
        lambda: [send.state for send in wake_ups(deck, chat)] == [READ] * count,
        "woken",
        lambda: [(send.state, send.reason) for send in wake_ups(deck, chat)],
    )
    return wake_ups(deck, chat)[-1].text


# --- Claude ------------------------------------------------------------------


def test_c4_a_program_that_dies_in_its_turn_wakes_its_chat_once_and_quotes_what_it_missed(deck):  # noqa: F811
    deck.chat()
    deck.chat("c2")
    deck.start()
    works(deck)
    works(deck, "other", chat="c2")
    for send_id in ("m2", "m3"):
        deck.send(send_id, f"words of {send_id}")
        deck.becomes(send_id, TAKEN)
    kill_holder(deck.hosts[-1]._holders["w-c1"])
    words = woken(deck)
    assert "your program stopped by itself while you were working" in words
    assert "the owner did not do it" in words
    assert words.index("words of m2") < words.index("words of m3")
    assert "2 message(s)" in words
    for send_id in ("m2", "m3"):
        deck.becomes(send_id, READ)
    assert deck.got()[-1] == words and len(deck.got()) == 4
    rests(deck)
    assert deck.door.chat("c2").working, "the other one never noticed"
    deck.stop()
    deck.start()
    until(lambda: deck.door.chat("c1").working is False)
    assert len(wake_ups(deck)) == 1 and wake_ups(deck, "c2") == []


@pytest.mark.parametrize("in_the_log", [False, True])
def test_c4_words_that_the_log_has_without_their_id_are_not_said_again(deck, in_the_log):  # noqa: F811
    deck.chat()
    deck.start()
    works(deck)
    deck.send("m2", "do this once")
    deck.becomes("m2", TAKEN)
    if in_the_log:
        line = {"type": "user", "uuid": "another", "message": {"content": "do this once"}}
        with open(deck.folder / "claude/projects/fake/s-c1.jsonl", "a") as log:
            log.write(json.dumps(line) + "\n")
    deck.kill_programs()
    words = woken(deck)
    assert ("do this once" in words) is not in_the_log
    assert ("1 earlier message(s)" in words) is in_the_log
    deck.becomes("m2", NOT_KNOWN if in_the_log else READ)


def test_c2_c13_an_update_cuts_only_what_ends_with_the_runner_and_says_so(deck):  # noqa: F811
    deck.options["hold_processes"] = False
    deck.chat()
    deck.start()
    works(deck)

    def would_cut():
        return deck.door.saver.read("SELECT would_cut FROM core_joined")[0][0]

    until(lambda: would_cut() == 1)
    for count in (1, 2):
        # The second update cuts the chat that the first one's message woke: told again.
        deck.stop()
        deck.start()
        words = woken(deck, count)
        assert "an update of AgentDeck stopped your program" in words
        until(lambda: deck.door.chat("c1").working)
    rests(deck)
    until(lambda: would_cut() == 0)


def test_c5_after_the_computer_stopped_unread_messages_are_counted_and_not_quoted(deck):  # noqa: F811
    deck.chat()
    deck.start()
    works(deck)
    deck.send("m2", "unread words")
    deck.becomes("m2", TAKEN)
    deck.stop()
    deck.kill_programs()
    deck.boot = "boot-2"
    deck.start()
    words = woken(deck)
    assert "The computer you run on stopped" in words
    assert "1 earlier message(s)" in words and "unread words" not in words
    assert deck.state("m2") == NOT_KNOWN
    assert len(deck.got()) == 3


@pytest.mark.parametrize("step", ["noticed", "claimed", "prepared", "written"])
def test_c6_a_runner_that_dies_at_any_step_of_a_wake_up_wakes_the_chat_once(
    deck,  # noqa: F811
    monkeypatch,
    step,
):
    deck.chat()
    deck.start()
    works(deck)
    deck.send("m2", "unread words")
    deck.becomes("m2", TAKEN)
    deck.stop()
    deck.kill_programs()
    died = threading.Event()
    write = ClaudeWorkerHost._write_user_message

    async def dies(*args, **also):
        died.set()
        raise Killed

    async def dies_after_writing(*args, **also):
        await write(*args, **also)
        while len(deck.got()) < 3:
            await asyncio.sleep(0.005)
        await dies()

    where, what = {
        "noticed": (runner.Runner, "_wake"),
        "claimed": (ClaudeChats, "deliver"),
        "prepared": (ClaudeWorkerHost, "_write_user_message"),
        "written": (ClaudeWorkerHost, "_write_user_message"),
    }[step]
    with monkeypatch.context() as patch:
        patch.setattr(where, what, dies_after_writing if step == "written" else dies)
        deck.start()
        assert died.wait(5)
        deck.stop()
    deck.start()
    until(
        lambda: wake_ups(deck)[-1].state in (READ, NOT_KNOWN),
        step,
        lambda: [(send.id, send.state, send.reason, send.attempt) for send in wake_ups(deck)],
    )
    (wake_up,) = wake_ups(deck)
    told = [text for text in deck.got() if "your program stopped" in text]
    assert len(told) == (wake_up.state == READ)
    if wake_up.state == READ:
        assert told[0].count("unread words") == 1
    deck.becomes("m2", wake_up.state)
    if step in ("noticed", "claimed", "written"):
        assert wake_up.state == READ


def test_c7_a_chat_that_a_person_stopped_or_that_only_rested_is_not_woken(deck):  # noqa: F811
    deck.chat()
    deck.chat("c2")
    deck.start()
    works(deck)
    works(deck, "other", chat="c2")
    rests(deck, "c2")
    stopped = Statement("UPDATE core_chats SET stopped_by_person = 1 WHERE id = 'c1'", (), 1)
    deck.door.saver.save(Step((stopped,)))
    deck.kill_programs()
    until(lambda: [send.state for send in wake_ups(deck)] == [CANCELLED])
    # The person's next message starts it again, and nothing is told of before.
    deck.send("m2", "go on")
    deck.becomes("m2", READ)
    assert not deck.door.chat("c1").stopped_by_person
    rests(deck)
    assert deck.got() == ["the job", "go on"] and wake_ups(deck, "c2") == []
    assert waking.open_reasons(deck.door.saver, "c1") == []


@pytest.fixture
def moving(deck, monkeypatch):  # noqa: F811
    """A chat that works and is on its way to another program, which starts at ``set()``."""
    web_tables(deck)
    deck.chat()
    with_leg(deck, "c1", f"{ACCOUNT}:s-c1")
    deliver, go_on, began = ClaudeChats.deliver, threading.Event(), threading.Event()

    async def held(host, key, *args, **also):
        if key == "chat-1" and also.get("fresh"):
            began.set()
            await asyncio.to_thread(go_on.wait, 10)
        return await deliver(host, key, *args, **also)

    monkeypatch.setattr(ClaudeChats, "deliver", held)
    deck.start()
    works(deck)
    deck.send("m2", "unread words")
    deck.becomes("m2", TAKEN)
    reserve(deck, "t1", f"{ACCOUNT}:s-c1")
    start(deck, session_token="t1", why="moved")
    assert began.wait(5)
    yield go_on
    go_on.set()


def test_a_chat_cut_during_its_move_is_woken_once_and_where_it_went(deck, moving):  # noqa: F811
    deck.kill_programs()
    until(lambda: [send.state for send in wake_ups(deck)] == [WAITING])
    moving.set()
    deck.becomes("s1", READ)
    words = woken(deck)
    assert words.count("unread words") == 1 and "you have worked since" in words
    assert deck.got("chat-1") == ["begin", words]
    assert deck.got() == ["the job", "unread words"], "nothing more where it was"
    deck.becomes("m2", READ)
    rests(deck, "c1")
    assert deck.door.chat("c1").worker_key == "chat-1" and len(deck.door.moves("c1")) == 1


def test_a_chat_that_a_person_stopped_is_not_woken_where_it_moves_to(deck, moving):  # noqa: F811
    stopped = Statement("UPDATE core_chats SET stopped_by_person = 1 WHERE id = 'c1'", (), 1)
    deck.door.saver.save(Step((stopped,)))
    deck.kill_programs()
    until(lambda: wake_ups(deck))
    moving.set()
    deck.becomes("s1", READ)
    until(lambda: [send.state for send in wake_ups(deck)] == [CANCELLED])
    assert deck.got("chat-1") == ["begin"]
    assert waking.open_reasons(deck.door.saver, "c1") == []


def test_the_end_of_the_program_that_a_chat_moved_from_wakes_nobody(deck, moving):  # noqa: F811
    moving.set()
    deck.becomes("s1", READ)
    until(lambda: deck.door.chat("c1").working is False)
    kill_holder(deck.hosts[-1]._holders["w-c1"])
    until(lambda: not deck.hosts[-1].has_live_worker("w-c1"))
    deck.send("m3", "go on")
    deck.becomes("m3", READ)
    assert wake_ups(deck) == [] and deck.got("chat-1") == ["begin", "go on"]


def test_an_answer_ends_a_persons_stop(deck):  # noqa: F811
    folder = deck.chat()
    deck.start()
    (folder / "ask").touch()
    deck.send("m1", "the job")
    until(lambda: deck.door.chat("c1").question)
    stopped = Statement("UPDATE core_chats SET stopped_by_person = 1 WHERE id = 'c1'", (), 1)
    deck.door.saver.save(Step((stopped,)))
    (folder / "go").unlink()
    asked = json.loads(deck.door.chat("c1").view)["open_questions"]
    said = {asked["questions"][0]["id"]: ["blue"]}
    deck.door.answer(
        "a1", chat="c1", sender="me", question=asked["id"], answers=said, decision=None
    )
    deck.becomes("a1", READ)
    deck.kill_programs()
    assert "your program stopped by itself" in woken(deck)


def test_c8_a_chat_that_crashes_on_its_wake_up_is_shown_and_not_woken_again(deck):  # noqa: F811
    deck.chat()
    deck.start()
    works(deck)
    deck.kill_programs()
    woken(deck)
    until(lambda: deck.door.chat("c1").working)
    deck.kill_programs()
    until(lambda: len(wake_ups(deck)) == 2)
    shown = wake_ups(deck)[1]
    assert shown.state == NOT_SENT and "needs a look" in shown.reason
    assert shown in deck.door.open_sends("c1")
    until(lambda: deck.door.chat("c1").working is False)
    # A person's message is a new start: a crash after it wakes the chat again.
    works(deck, "m2", "try once more")
    deck.kill_programs()
    until(lambda: [send.state for send in wake_ups(deck)] == [READ, NOT_SENT, READ])
    assert len(deck.got()) == 4


@pytest.fixture
def systemd(monkeypatch):
    """What systemd says of a program that ended, and ``may_answer``: whether it does yet."""
    said = SimpleNamespace(result=RESULT_OOM_KILL, may_answer=threading.Event())

    async def answers(unit):
        while not said.may_answer.is_set():
            await asyncio.sleep(0.005)
        if said.result is None:
            raise OSError("no answer")
        return said.result

    scope = AsyncMock(return_value=("fake.scope", ["env"]))
    monkeypatch.setattr(ClaudeWorkerHost, "_memory_scope", scope)
    monkeypatch.setattr(worker_limits, "scope_result", answers)
    monkeypatch.setattr(worker_limits, "clear_scope", AsyncMock())
    return said


def dies_unexplained(deck, settling=True):  # noqa: F811
    """The program dies, and the runner looks at its chat before systemd has said why."""
    host = deck.hosts[-1]
    deck.kill_programs()
    until(lambda: not host.has_live_worker("w-c1") and bool(host.settling) is settling)
    looked = []
    snapshot_of = host.snapshot_of
    host.snapshot_of = lambda keys: looked.append(1) or snapshot_of(keys)
    for count in (1, 2):
        deck._loop.call_soon_threadsafe(host.on_state_change, "w-c1")
        until(lambda count=count: len(looked) >= count, "looked")
    assert deck.door.saver.read("SELECT 1 FROM core_reasons") == []


@pytest.mark.parametrize("result", [RESULT_OOM_KILL, "", None])
def test_a_cut_is_told_once_it_is_known_why_the_program_ended(deck, systemd, result):  # noqa: F811
    systemd.result = result
    deck.chat()
    deck.start()
    works(deck)
    dies_unexplained(deck)
    assert deck.door.chat("c1").working, "what the cut is judged by is not cleared before it"
    systemd.may_answer.set()
    words = woken(deck)
    assert "your program stopped by itself while you were working" in words
    assert (MEMORY_ADVICE in words) is (result == RESULT_OOM_KILL)
    assert deck.got() == ["the job", words]


def test_a_cut_waits_for_the_last_words_of_the_program_too(deck, systemd, monkeypatch):  # noqa: F811
    read, reader_ended = threading.Event(), ClaudeWorkerHost._reader_ended

    async def ends_late(host, key, live):
        while not read.is_set():
            await asyncio.sleep(0.005)
        await reader_ended(host, key, live)

    monkeypatch.setattr(ClaudeWorkerHost, "_reader_ended", ends_late)
    systemd.may_answer.set()
    deck.chat()
    deck.start()
    works(deck)
    dies_unexplained(deck, settling=False)
    read.set()
    assert MEMORY_ADVICE in woken(deck)


@pytest.mark.parametrize("first", ["the runner's look", "the message"])
def test_a_message_waits_until_it_is_known_why_the_program_ended(deck, systemd, first):  # noqa: F811
    deck.chat()
    deck.start()
    works(deck)
    dies_unexplained(deck)
    deck.send("m2", "go on")
    until(lambda: deck.door.chat("c1").id in deck.runner._held_up, "held up")
    assert deck.state("m2") == WAITING and deck.got() == ["the job"]
    note = deck.runner._note
    if first == "the message":
        deck.runner._note = lambda *_: None
    systemd.may_answer.set()
    until(lambda: not deck.hosts[-1].settling)
    deck._loop.call_soon_threadsafe(deck.runner._try_now.set)
    deck.becomes("m2", READ)
    deck.runner._note = note
    deck._loop.call_soon_threadsafe(note, ACCOUNT, "w-c1")
    rests(deck)
    words = woken(deck)
    assert MEMORY_ADVICE in words and deck.got() == ["the job", "go on", words]


def test_a_cut_is_told_when_the_runner_stops_before_it_knows_why(deck, systemd):  # noqa: F811
    deck.chat()
    deck.start()
    works(deck)
    dies_unexplained(deck)
    deck.stop()
    deck.start()
    words = woken(deck)
    assert "your program stopped by itself" in words and MEMORY_ADVICE not in words
    assert deck.got() == ["the job", words]


def test_a_second_memory_stop_is_shown_with_its_advice_and_left_to_the_retry(deck, systemd):  # noqa: F811
    systemd.may_answer.set()
    deck.chat()
    deck.start()
    works(deck)
    deck.kill_programs()
    woken(deck)
    until(lambda: deck.door.chat("c1").working)
    deck.kill_programs()
    until(lambda: len(wake_ups(deck)) == 2)
    shown = wake_ups(deck)[1]
    assert shown.state == NOT_SENT and MEMORY_ADVICE in shown.text and len(deck.got()) == 2
    assert deck.hosts[-1].snapshot_of(["w-c1"])["w-c1"]["exit_reason"] == EXIT_MEMORY_CAP


def test_lost_background_work_is_told_once_it_is_known_why_the_program_ended(deck, systemd):  # noqa: F811
    deck.chat()
    deck.start()
    works(deck)
    rests(deck)
    deck.hosts[-1]._live["w-c1"].background_agents["helper-1"] = time.time()
    dies_unexplained(deck)
    systemd.may_answer.set()
    words = woken(deck)
    assert "helper agent helper-1" in words and MEMORY_ADVICE in words


def test_c9_a_wake_up_waits_for_a_place_and_a_persons_message_goes_before_it(deck):  # noqa: F811
    deck.options["max_workers"] = 1
    deck.chat()
    deck.chat("c2")
    deck.start()
    works(deck)
    works(deck, "other", chat="c2")  # a person's messages go over the limit
    kill_holder(deck.hosts[-1]._holders["w-c1"])
    until(lambda: [send.state for send in wake_ups(deck)] == [WAITING])
    works(deck, "m2", "by a person")
    assert wake_ups(deck)[0].state == WAITING and wake_ups(deck)[0].attempt == 0
    rests(deck)
    words = woken(deck)
    assert deck.got() == ["the job", "by a person", words]
    assert "This note could not reach you then, and you have worked since" in words


def test_c9_a_wake_up_refused_for_now_goes_back_with_what_it_told(deck, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "TRY_AGAIN_EVERY_S", 0.05)
    deck.chat()
    deck.start()
    works(deck)
    deliver, refused = ClaudeChats.deliver, []

    async def full(host, key, text, **also):
        if len(refused) < 2:
            refused.append(text)
            assert also["automated"]
            return codex_chats.DeliverResult(False, "rejected", reason="at_capacity")
        return await deliver(host, key, text, **also)

    monkeypatch.setattr(ClaudeChats, "deliver", full)
    deck.kill_programs()
    words = woken(deck)
    assert refused == [words] * 2 and deck.got() == ["the job", words]


def test_c9_a_message_refused_for_now_does_not_ring_for_itself(deck, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "TRY_AGAIN_APART_S", 0.3)
    deck.chat()
    deck.start()
    deliver, tries, full = ClaudeChats.deliver, [], [True]

    async def refuses(host, key, text, **also):
        tries.append(text)
        if full:
            return codex_chats.DeliverResult(False, "rejected", reason="at_capacity")
        return await deliver(host, key, text, **also)

    monkeypatch.setattr(ClaudeChats, "deliver", refuses)
    deck.send("m1", "the first")
    until(lambda: tries)
    time.sleep(0.25)
    # Two: the agents' joining may give it one more try. It was several a second, live (#6661).
    assert len(tries) <= 2
    before = len(tries)
    deck.send("m2", "the second")  # something new is tried at once
    until(lambda: len(tries) > before)
    full.clear()
    deck._loop.call_soon_threadsafe(deck.hosts[-1].on_state_change, None)
    deck.becomes("m2", READ)
    assert deck.got() == ["the first", "the second"]


@pytest.mark.parametrize("tried", [False, True])
def test_c9_send_again_on_a_wake_up_that_waited_too_long_tells_what_happened(
    deck,  # noqa: F811
    monkeypatch,
    tried,
):
    deck.chat()
    deck.start()
    works(deck)
    deck.send("m2", "unread words")
    deck.becomes("m2", TAKEN)
    deliver, has_place, full = ClaudeChats.deliver, ClaudeChats.has_place, [True]

    async def refuses(host, *args, **also):
        if full:
            return codex_chats.DeliverResult(False, "rejected", reason="at_capacity")
        return await deliver(host, *args, **also)

    monkeypatch.setattr(ClaudeChats, "deliver", refuses)
    monkeypatch.setattr(
        ClaudeChats,
        "has_place",
        lambda *args, **also: (tried or not full) and has_place(*args, **also),
    )
    deck.kill_programs()
    until(lambda: wake_ups(deck) and wake_ups(deck)[0].attempt >= tried)
    overdue = "UPDATE core_sends SET deadline_at = 1 WHERE kind = 'wake-up'"
    deck.door.saver.save(Step((Statement(overdue, (), 1),)))
    deck.becomes(wake_ups(deck)[0].id, NOT_SENT)
    full.clear()
    again, _ = deck.door.send_again(wake_ups(deck)[0].id)
    deck.becomes(again, READ)
    words = deck.got()[-1]
    assert "your program stopped by itself" in words and "unread words" in words
    deck.becomes("m2", READ)
    assert deck.got().count(words) == 1 and waking.open_reasons(deck.door.saver, "c1") == []


def test_c10_two_reasons_are_told_in_one_message_and_a_request_only_once(deck):  # noqa: F811
    deck.nudges = RestartNudgeRegistry(deck.folder / "nudge.json", ttl_s=3600)
    deck.chat()
    deck.chat("c2")
    deck.start()
    works(deck)
    deck.stop()
    deck.kill_programs()
    for session in ("s-c1", "s-c2", "nobody"):
        deck.nudges.register(f"{ACCOUNT}:{session}")
    deck.nudges.register(f"{ACCOUNT}:s-old", now=time.time() - 7200)
    deck.start()
    words = woken(deck)
    assert "You asked to be told" in words and "while you were working" in words
    assert "You asked to be told" in woken(deck, chat="c2")
    assert deck.nudges.entries() == []
    rests(deck)
    deck.stop()
    deck.start()
    until(lambda: deck.door.chat("c1").working is False)
    assert len(wake_ups(deck)) == len(wake_ups(deck, "c2")) == 1


@pytest.mark.parametrize("how", ["died", "died with no runner", "made room"])
def test_c11_a_resting_chat_is_told_what_background_work_it_lost(deck, monkeypatch, how):  # noqa: F811
    deck.chat()
    deck.start()
    works(deck)
    rests(deck)

    async def start_helper():
        host = deck.hosts[-1]
        live = host._live["w-c1"]
        live.background_agents["helper-1"] = time.time()
        host._holders["w-c1"].background_agents["helper-1"] = time.time()
        host._save_state()
        if how == "made room":
            host._note_lost_background("w-c1", live)
            live.background_agents.clear()
            host.on_state_change("w-c1")

    asyncio.run_coroutine_threadsafe(start_helper(), deck._loop).result(10)
    if how != "made room":
        if how == "died with no runner":
            deck.stop()
        deck.kill_programs()
        if how == "died with no runner":
            deck.start()
    words = woken(deck)
    assert "helper agent helper-1" in words and "Its result is never coming" in words
    assert ("to make room" in words) is (how == "made room")
    until(lambda: deck.hosts[-1].owed_lost_background() == [])


def test_c12_an_account_that_cannot_be_joined_is_tried_again_and_stops_nobody(deck):  # noqa: F811
    deck.chat()
    tries = []

    def broken():
        tries.append(1)
        if len(tries) < 3:
            raise OSError("no such account")
        return deck.connect()

    other = Deck.connect
    deck.connections = {"claude_code:broken": broken, ACCOUNT: lambda: other(deck)}
    deck.start()
    deck.send("m1")
    deck.becomes("m1", READ)
    until(lambda: len(tries) == 3)
    until(lambda: len(deck.door.saver.read("SELECT 1 FROM core_joined")) == 2)


def test_c14_a_chat_whose_program_was_closed_goes_on_with_its_settings(deck, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "ALIVE_EVERY_S", 0.01)
    monkeypatch.setattr(runner, "COLLECT_IDLE_EVERY_S", 0.0)
    deck.options["idle_after_s"] = 0.05
    deck.chat()
    deck.workers[0] |= {"model": "opus", "permission_mode": "plan"}
    (deck.folder / "state/test.json").write_text(json.dumps({"workers": deck.workers}))
    deck.start()
    works(deck)
    rests(deck)
    host = deck.hosts[-1]
    until(lambda: not host.has_live_worker("w-c1"), "closed")
    # Not closed a second time: a stop in the middle of that waits HOLDER_EXIT_WAIT_S.
    host.idle_after_s = 3600.0
    spawned = []
    command = ClaudeWorkerHost._command

    def noted(host, session, **also):
        spawned.append((session, also["model"], also["permission_mode"]))
        return command(host, session, **also)

    monkeypatch.setattr(ClaudeWorkerHost, "_command", noted)
    deck.send("m2", "again")
    deck.becomes("m2", READ)
    assert spawned == [("s-c1", "opus", "plan")]
    assert "again" in deck.got()[-1], "in the same folder"
    assert wake_ups(deck) == []


# --- Codex -------------------------------------------------------------------


class Codex(Service):
    """The stand-in for Codex, which also writes its chats' logs as Codex 0.180.0 does."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.deaf = False
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever)
        self._thread.start()

    def do(self, work):
        return asyncio.run_coroutine_threadsafe(work, self.loop).result(10)

    def close(self) -> None:
        self.do(self.crash())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(10)
        self.loop.close()
        self.folder.cleanup()

    def rollout(self, name):
        path = self.root / f"sessions/2026/12/30/rollout-now-{name}.jsonl"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            head = {"type": "session_meta", "payload": {"originator": "agentdeck"}}
            path.write_text(json.dumps(head) + "\n")
        return path

    def _answer(self, socket, method, params):
        result = super()._answer(socket, method, params)
        if method in ("turn/start", "turn/steer") and not self.deaf:
            item = {
                "type": "UserMessage",
                "client_id": params.get("clientUserMessageId"),
                "content": params["input"],
            }
            line = {"type": "event_msg", "payload": {"type": "item_completed", "item": item}}
            with open(self.rollout(params["threadId"]), "a") as log:
                log.write(json.dumps(line) + "\n")
        return result

    def got(self) -> list[str]:
        return [
            [part["text"] for part in params["input"] if "text" in part][-1]
            for method, params in self.sent
            if method in ("turn/start", "turn/steer")
        ]

    def finish(self, name="t1") -> None:
        self.do(self.tell("turn/completed", self.end(name)))


TURNS = ("turn/start", "turn/steer")


@pytest.fixture
def codex(deck, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(appserver, "RECONNECT_FIRST_S", 0.01)
    monkeypatch.setattr(appserver, "APP_SERVER_SOCKET_WAIT_S", 2.0)
    root = tmp_path / "codex"
    root.mkdir()
    service = Codex(root)
    service.do(service.start())
    for name, value in {
        "_backend_identity": lambda _self: ("codex-test.service", service.path),
        "_ensure_persistent_backend": AsyncMock(return_value=service.path),
        "_backend_version_stale": AsyncMock(return_value=False),
    }.items():
        monkeypatch.setattr(CodexAppServer, name, value)
    account = Account(CODEX, "codex", "main", root)

    def client(**callbacks):
        return CodexAppServer(
            account,
            persistent_backend=True,
            shelf=Shelf(root / "rules"),
            identity=lambda _thread: ("a token", "primary"),
            **callbacks,
        )

    deck.connections = {CODEX: lambda: CodexChats(account, client)}
    service.turns["t1"] = []
    service.rollout("t1")
    columns = "(id, account, worker_key, session, role)"
    values = ("c1", CODEX, "t1", "t1", "primary")
    insert = Statement(f"INSERT INTO core_chats {columns} VALUES (?, ?, ?, ?, ?)", values, 1)
    deck.door.saver.save(Step((insert,)))
    yield service
    deck.stop()
    service.close()


def test_c1_messages_to_a_codex_chat_start_a_turn_or_join_it_and_are_proven_read(deck, codex):  # noqa: F811
    deck.start()
    deck.send("m1", "start")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    deck.send("m2", "join")
    deck.becomes("m2", READ)
    assert [name for name, _ in codex.sent if name.startswith("turn/s")] == [
        "turn/start",
        "turn/steer",
    ]
    ids = [params["clientUserMessageId"] for name, params in codex.sent if name[:6] == "turn/s"]
    assert ids == [records.provider_id("m1"), records.provider_id("m2")]
    codex.finish()
    until(lambda: deck.door.chat("c1").working is False)
    assert deck.door.chat("c1").last_end == "completed" and wake_ups(deck) == []


def test_c1_a_message_that_codex_refuses_is_not_sent_and_one_it_never_answered_is_not_known(
    deck,  # noqa: F811
    codex,
    monkeypatch,
):
    deck.start()
    request, fails = CodexAppServer._request, []

    async def answers(client, method, params, **also):
        if method == "turn/start" and fails:
            raise fails.pop()
        return await request(client, method, params, **also)

    monkeypatch.setattr(CodexAppServer, "_request", answers)
    refused = AppServerError("no such model")
    refused.rpc_error = {"code": -32600, "message": "no such model"}
    for send_id, error, ends in (
        ("m1", refused, NOT_SENT),
        ("m2", AppServerError("the connection was lost"), NOT_KNOWN),
    ):
        fails.append(error)
        deck.send(send_id, send_id)
        deck.becomes(send_id, ends)
    assert codex.got() == []
    deck.send("m3", "after them")
    deck.becomes("m3", READ)


@pytest.mark.parametrize("trouble", [None, "refused", "answer lost"])
def test_c1_rules_go_before_a_codex_turn_and_never_decide_what_became_of_the_message(
    deck,  # noqa: F811
    codex,
    monkeypatch,
    trouble,
):
    assert publish(codex.root / "rules", Rules("[quiet] Say little."))
    request = CodexAppServer._request

    async def answers(client, method, params, **also):
        result = await request(client, method, params, **also)
        if method == "thread/inject_items" and trouble:
            error = AppServerError(trouble)
            error.rpc_error = {"message": trouble} if trouble == "refused" else None
            raise error
        return result

    monkeypatch.setattr(CodexAppServer, "_request", answers)
    deck.start()
    deck.send("m1", "start")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    deck.send("m2", "join")
    deck.becomes("m2", READ)
    wrote = [name for name, _ in codex.sent if name in ("thread/inject_items", *TURNS)]
    assert wrote == ["thread/inject_items", *TURNS], "no rules into a running turn"
    told = next(params for name, params in codex.sent if name == "thread/inject_items")
    assert "[quiet] Say little." in json.dumps(told)
    assert codex.got() == ["start", "join"], "the person's words are as they were"


def test_c2_a_codex_turn_goes_on_over_a_restart_of_the_runner(deck, codex):  # noqa: F811
    deck.start()
    deck.send("m1", "start")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    assert deck.door.saver.read("SELECT would_cut FROM core_joined") == [(0,)]
    codex.do(codex.tell_request(codex.ask("t1")))
    until(lambda: deck.door.chat("c1").question)
    question = json.loads(deck.door.chat("c1").question)
    deck.stop()
    deck.start()
    until(lambda: deck.door.chat("c1").question)
    assert json.loads(deck.door.chat("c1").question)["id"] == question["id"]
    assert deck.door.chat("c1").working
    deck.stop()
    codex.end("t1")
    codex.waiting.clear()
    deck.start()
    until(lambda: deck.door.chat("c1").working is False)
    until(lambda: deck.door.chat("c1").last_end == "completed")
    assert codex.got() == ["start"] and wake_ups(deck) == []


@pytest.mark.parametrize("own_service", [True, False])
@pytest.mark.parametrize("runner_too", [False, True])
def test_c3_a_crash_of_the_codex_service_wakes_its_working_chat_once(
    deck,  # noqa: F811
    codex,
    monkeypatch,
    runner_too,
    own_service,
):
    if not own_service:  # #6849: on a Mac, or with the setting off, Codex is the runner's child

        async def child(*_command, **_options):
            return await connect_service(codex.path, wait_s=2.0, message_limit=1 << 20)

        def client(**callbacks):
            account = Account(CODEX, "codex", "main", codex.root)
            identity = {"identity": lambda _thread: ("a token", "primary")}
            return CodexAppServer(
                account,
                persistent_backend=False,
                process_factory=child,
                shelf=Shelf(codex.root / "rules"),
                **identity,
                **callbacks,
            )

        monkeypatch.setattr(CodexAppServer, "_stop_leftover_service", AsyncMock())
        account = Account(CODEX, "codex", "main", codex.root)
        made = []

        def connect():
            made.append(CodexChats(account, client, own_service=False))
            return made[-1]

        deck.connections = {CODEX: connect}
    codex.turns["t2"] = []
    codex.rollout("t2")
    values = ("c2", CODEX, "t2", "t2", "primary")
    columns = "(id, account, worker_key, session, role)"
    insert = Statement(f"INSERT INTO core_chats {columns} VALUES (?, ?, ?, ?, ?)", values, 1)
    deck.door.saver.save(Step((insert,)))
    deck.start()
    deck.send("m1", "start")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    codex.deaf = True
    deck.send("m2", "unread words")
    deck.becomes("m2", TAKEN)
    assert own_service or made[-1].cut_by_a_restart() == ["t1"]
    if runner_too:
        deck.stop()
    codex.do(codex.crash())
    codex.deaf = False
    codex.do(codex.start())
    if runner_too:
        deck.start()
    words = woken(deck)
    by_itself = own_service or not runner_too
    assert ("your program stopped by itself" in words) is by_itself and "unread words" in words
    deck.becomes("m2", READ)
    codex.finish()
    until(lambda: deck.door.chat("c1").working is False)
    assert codex.got() == ["start", "unread words", words]
    assert len(wake_ups(deck)) == 1 and wake_ups(deck, "c2") == []


@pytest.mark.parametrize("arrived", [True, False])
def test_c2_a_codex_message_on_its_way_when_the_runner_dies_is_never_sent_twice(
    deck,  # noqa: F811
    codex,
    monkeypatch,
    arrived,
):
    deck.start()
    hand_over, died = CodexAppServer.hand_over, threading.Event()

    async def dies(client, *args, **also):
        if arrived:
            await hand_over(client, *args, **also)
        died.set()
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(CodexAppServer, "hand_over", dies)
        deck.send("m1", "once")
        assert died.wait(5)
        deck.stop()
    deck.start()
    deck.becomes("m1", READ if arrived else NOT_KNOWN)
    assert codex.got() == ["once"] * arrived
    assert wake_ups(deck) == [], "nothing of this chat was cut"


@pytest.mark.parametrize("written", [False, True])
def test_c2_a_codex_message_that_an_update_met_before_it_was_written_goes_afterwards(
    deck,  # noqa: F811
    codex,
    monkeypatch,
    written,
):
    deck.start()
    hand_over, met = CodexAppServer.hand_over, threading.Event()

    async def slow(client, *args, before_write, **also):
        if written:
            await hand_over(client, *args, before_write=before_write, **also)
        met.set()
        await asyncio.sleep(60)

    with monkeypatch.context() as patch:
        patch.setattr(CodexAppServer, "hand_over", slow)
        deck.send("m1", "once")
        assert met.wait(5)
        deck.stop()
    assert deck.state("m1") == ("handing over" if written else WAITING)
    deck.start()
    deck.becomes("m1", READ)
    assert codex.got() == ["once"]


def test_c14_a_resting_codex_chat_is_put_away_and_comes_back_with_its_next_message(
    deck,  # noqa: F811
    codex,
    monkeypatch,
):
    monkeypatch.setattr(runner, "ALIVE_EVERY_S", 0.01)
    monkeypatch.setattr(runner, "COLLECT_IDLE_EVERY_S", 0.0)
    monkeypatch.setitem(CodexAppServer.unload_idle.__kwdefaults__, "idle_for", 0.0)

    def calls():
        names = ("thread/resume", "thread/unsubscribe", *TURNS)
        return [name for name, _ in codex.sent if name in names]

    deck.start()
    deck.send("m1", "start")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    assert "thread/unsubscribe" not in calls(), "not while it works"
    codex.finish()
    until(lambda: calls()[-1] == "thread/unsubscribe")
    deck.send("m2", "again")
    deck.becomes("m2", READ)
    assert calls()[-3:] == ["thread/unsubscribe", "thread/resume", "turn/start"]
    assert codex.got() == ["start", "again"] and wake_ups(deck) == []


def test_c2_c7_a_resting_codex_chat_is_not_asked_about_after_each_restart(deck, codex, monkeypatch):  # noqa: F811
    asked, hosts = [], []
    settle = CodexChats.settle_turns

    async def noted(host, working):
        asked.append(set(working))
        hosts.append(host)
        await settle(host, working)

    monkeypatch.setattr(CodexChats, "settle_turns", noted)
    deck.start()
    deck.send("m1", "start")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    # Ended by the deck itself: it is no crash, however often the runner starts after it.
    stop = asyncio.run_coroutine_threadsafe(hosts[-1].stop_worker("t1"), deck._loop)
    assert stop.result(10).accepted
    codex.do(codex.tell("turn/completed", codex.end("t1", "interrupted")))
    until(lambda: deck.door.chat("c1").working is False)
    ended = deck.door.chat("c1").last_end_at
    assert ended
    for _ in range(3):
        deck.stop()
        deck.start()
        until(lambda: deck.door.saver.read("SELECT 1 FROM core_joined"))
    assert asked == [set()] * 4
    assert deck.door.chat("c1").last_end_at == ended and wake_ups(deck) == []


def test_c8_a_restart_in_the_woken_turn_does_not_make_a_codex_chat_wake_again(deck, codex):  # noqa: F811
    deck.start()
    deck.send("m1", "start")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    codex.do(codex.crash())
    codex.do(codex.start())
    words = woken(deck)
    until(lambda: deck.door.chat("c1").working)
    began = deck.door.chat("c1").working_since
    deck.stop()
    deck.start()
    until(lambda: deck.door.saver.read("SELECT 1 FROM core_joined"))
    until(lambda: deck.door.chat("c1").working)
    assert deck.door.chat("c1").working_since == began
    codex.do(codex.crash())
    codex.do(codex.start())
    until(lambda: [send.state for send in wake_ups(deck)] == [READ, NOT_SENT])
    assert "needs a look" in wake_ups(deck)[1].reason and codex.got() == ["start", words]


def test_c12_signs_of_life_keep_the_accounts_row(deck, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "ALIVE_EVERY_S", 0.01)
    deck.chat()
    deck.start()
    row = "SELECT rowid, alive_at FROM core_joined"
    until(lambda: deck.door.saver.read(row))
    # A row that is replaced would start again from what the table says when nothing is told.
    deck.door.saver.save(Step((Statement("UPDATE core_joined SET rowid = 77", (), 1),)))
    ((_, first),) = deck.door.saver.read(row)
    until(lambda: deck.door.saver.read(row)[0][1] != first)
    assert deck.door.saver.read(row)[0][0] == 77
