"""The rest of the new core's door (#6694): starts, moves, side chats, pictures, answers, stop."""

# ruff: noqa: F811 -- a fixture is an argument by its own name
from __future__ import annotations

import asyncio
import functools
import json
import os
import shutil
import sqlite3
import threading
import time

import httpx
import pytest
from test_core import ACCOUNT, Deck, Killed, deck, until  # noqa: F401 -- ``deck`` is a fixture

from agentdeck.chats import CoreChats, Tie
from agentdeck.core import asking, records
from agentdeck.core.door import OtherContent, Refused
from agentdeck.core.records import CANCELLED, NOT_KNOWN, NOT_SENT, READ, WAITING
from agentdeck.db import Db, DeliveryRoute
from agentdeck.providers.claude_code.worker import ClaudeWorkerHost
from agentdeck.runtime_socket import runner_socket_path, runtime_socket_path
from agentdeck.saving import Statement, Step


def start(deck: Deck, send_id: str = "s1", key: str = "chat-1", **also):
    folder = deck.folder / key
    folder.mkdir(exist_ok=True)
    (folder / "go").touch()
    asked = {"account": ACCOUNT, "worker_key": key, "sender": "person", "text": "begin"}
    options = {"cwd": str(folder), "delegated": False, "role": "primary"}
    return deck.door.start(send_id, **(asked | options | also))


def moved(deck: Deck, chat: str) -> list[tuple]:
    """The chat's moves, without their times."""
    return [(*row[:5], row[6]) for row in deck.door.moves(chat)]


def test_b1_a_start_makes_one_chat_that_takes_messages_and_a_repeat_makes_no_other(deck):
    deck.start()
    assert start(deck).state == WAITING
    # A message for a chat that is still starting waits behind the start.
    chat = deck.door.chat_of_worker(ACCOUNT, "chat-1")
    deck.send("m1", "next", chat=chat)
    deck.becomes("s1", READ)
    deck.becomes("m1", READ)
    assert start(deck).state == READ, "the same press again"
    (one,) = deck.door.chats()
    assert (one.id, one.worker_key) == (chat, "chat-1")
    assert deck.got("chat-1") == ["begin", "next"]
    assert moved(deck, chat) == [(1, None, None, f"{ACCOUNT}:{one.session}", 0, "start")]
    with pytest.raises(OtherContent):
        start(deck, text="something else")


def test_b1_a_start_with_no_room_can_be_asked_again_and_then_starts_once(deck):
    """The Work Controller asks under the same id until the account has room (#6661)."""
    deck.options["max_workers"] = 1
    deck.chat()
    deck.start()
    deck.send("m1", "holds the only place")
    deck.becomes("m1", READ)
    start(deck, role="work")
    deck.becomes("s1", NOT_SENT)
    assert deck.door.send_of("s1").reason == "at_capacity"
    # Asked for as before, or for another account or model.
    assert start(deck, role="work", model="opus").state == WAITING
    deck.becomes("s1", NOT_SENT)
    deck.hosts[-1].max_workers = 2
    assert start(deck, role="work").state == WAITING
    deck.becomes("s1", READ)
    assert start(deck, role="work").state == READ, "once it began, it is a repeat"
    assert deck.got("chat-1") == ["begin"] and len(deck.door.chats()) == 2


@pytest.mark.parametrize("when", ["before", "after"])
def test_b1_a_runner_that_dies_during_a_start_never_starts_twice(deck, monkeypatch, when):
    deliver = ClaudeWorkerHost.deliver

    died = threading.Event()

    async def dies(host, *args, **also):
        if when == "after":
            await deliver(host, *args, **also)
        died.set()
        raise Killed

    monkeypatch.setattr(ClaudeWorkerHost, "deliver", dies)
    deck.start()
    start(deck)
    assert died.wait(5)
    deck.stop()
    assert deck.state("s1") == records.HANDING_OVER
    monkeypatch.setattr(ClaudeWorkerHost, "deliver", deliver)
    deck.start()
    if when == "before":
        deck.becomes("s1", NOT_SENT)
        assert not deck.door.chats() and deck.got("chat-1") == []
    else:
        deck.becomes("s1", READ)
        assert len(deck.door.chats()) == 1 and deck.got("chat-1") == ["begin"]


def test_b1_a_start_that_a_power_cut_may_have_cut_is_not_known(deck, monkeypatch):
    died = threading.Event()

    async def dies(*args, **also):
        died.set()
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(ClaudeWorkerHost, "deliver", dies)
        deck.start()
        start(deck)
        assert died.wait(5)
        deck.stop()
    deck.boot = "boot-2"
    deck.start()
    deck.becomes("s1", NOT_KNOWN)
    assert deck.got("chat-1") == []


def web_tables(deck: Deck) -> None:
    """The web's own tables that name chats, as its database has them."""
    from agentdeck.db import Db

    Db(deck.folder / "deck.db").close()


WHEN = "2026-12-30T00:00:00+00:00"


def reserve(deck: Deck, token: str, source: str) -> None:
    deck.door.saver.save(
        Step(
            (
                Statement(
                    "INSERT OR REPLACE INTO chat_successors VALUES (?, ?, NULL, ?, NULL)",
                    (source, token, WHEN),
                    1,
                ),
            )
        )
    )


def with_leg(deck: Deck, chat: str, session: str) -> None:
    deck.door.saver.save(
        Step(
            (
                Statement("INSERT INTO chats VALUES (?, ?)", (chat, WHEN), 1),
                Statement("INSERT INTO chat_legs VALUES (?, 0, ?, ?)", (chat, session, WHEN), 1),
            )
        )
    )


def test_b2_a_move_keeps_the_chat_and_its_waiting_messages(deck):
    web_tables(deck)
    deck.chat()
    with_leg(deck, "c1", f"{ACCOUNT}:s-c1")
    deck.start()
    deck.send("m1", "before")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working is False)
    reserve(deck, "t1", f"{ACCOUNT}:s-c1")
    start(deck, session_token="t1", why="moved")
    deck.send("m2", "after")
    deck.becomes("m2", READ)
    assert deck.got("c1") == ["before"] and deck.got("chat-1") == ["begin", "after"]
    chat = deck.door.chat("c1")
    assert (chat.worker_key, chat.moving_to) == ("chat-1", None)
    now = f"{ACCOUNT}:{chat.session}"
    assert moved(deck, "c1") == [(1, f"{ACCOUNT}:s-c1", 1, now, 0, "moved")]
    legs = "SELECT session_key FROM chat_legs WHERE chat_id = 'c1' ORDER BY position"
    assert [row[0] for row in deck.door.saver.read(legs)] == [f"{ACCOUNT}:s-c1", now]
    assert start(deck, session_token="t1", why="moved").state == READ, "the same move again"
    assert len(moved(deck, "c1")) == 1 and deck.door.chat("c1").moving_to is None


def test_b2_a_repeated_move_is_not_made_again_after_the_chat_moved_on(deck):
    web_tables(deck)
    deck.chat()
    with_leg(deck, "c1", f"{ACCOUNT}:s-c1")
    deck.start()
    reserve(deck, "t1", f"{ACCOUNT}:s-c1")
    start(deck, session_token="t1", why="moved")
    deck.becomes("s1", READ)
    reserve(deck, "t2", f"{ACCOUNT}:{deck.door.chat('c1').session}")
    start(deck, "s2", "chat-2", session_token="t2", why="moved")
    deck.becomes("s2", READ)
    there, moves = deck.door.chat("c1"), deck.door.moves("c1")
    assert there.worker_key == "chat-2" and len(moves) == 2
    assert start(deck, session_token="t1", why="moved").state == READ, "the first move again"
    deck.send("m1", "still here")
    deck.becomes("m1", READ)
    assert deck.door.moves("c1") == moves
    assert deck.door.chat("c1").session == there.session
    assert deck.got("chat-1") == ["begin"] and deck.got("chat-2") == ["begin", "still here"]


def test_b2_the_old_program_never_takes_a_moved_chat_back(deck):
    web_tables(deck)
    deck.chat()
    with_leg(deck, "c1", f"{ACCOUNT}:s-c1")
    deck.start()
    deck.send("m1")
    deck.becomes("m1", READ)
    reserve(deck, "t1", f"{ACCOUNT}:s-c1")
    start(deck, session_token="t1")
    deck.becomes("s1", READ)
    session = deck.door.chat("c1").session
    host = deck.hosts[-1]
    host._records["w-c1"].model = "changed"
    deck._loop.call_soon_threadsafe(host.on_state_change, "w-c1")
    deck.send("m2")
    deck.becomes("m2", READ)
    chat = deck.door.chat("c1")
    assert (chat.session, chat.model) == (session, None)
    assert len(moved(deck, "c1")) == 1


def test_b2_a_second_move_of_a_moving_chat_is_refused_and_an_overdue_one_frees_it(deck):
    web_tables(deck)
    deck.chat()
    with_leg(deck, "c1", f"{ACCOUNT}:s-c1")
    reserve(deck, "t1", f"{ACCOUNT}:s-c1")
    start(deck, session_token="t1")
    assert deck.door.chat("c1").moving_to == ACCOUNT
    with pytest.raises(Refused, match="already moving"):
        start(deck, "s2", "chat-2", session_token="t1")
    deck.door.cancel("s1")
    assert deck.door.chat("c1").moving_to is None
    start(deck, "s3", "chat-3", session_token="t1")
    late = "UPDATE core_sends SET deadline_at = 1 WHERE id = 's3'"
    deck.door.saver.save(Step((Statement(late, (), 1),)))
    deck.door.settle_overdue()
    assert deck.state("s3") == NOT_SENT and deck.door.chat("c1").moving_to is None
    deck.start()
    deck.send("m1", "stays")
    deck.becomes("m1", READ)
    assert deck.got("c1") == ["stays"] and moved(deck, "c1") == []


def test_b2_an_id_that_the_web_gave_a_new_chat_first_stays(deck, monkeypatch):
    web_tables(deck)
    deliver = ClaudeWorkerHost.deliver

    async def seen_first(host, key, *args, **also):
        result = await deliver(host, key, *args, **also)
        await asyncio.to_thread(with_leg, deck, "web", f"{ACCOUNT}:{result.session_id}")
        return result

    monkeypatch.setattr(ClaudeWorkerHost, "deliver", seen_first)
    deck.start()
    start(deck)
    first = deck.door.chat_of_worker(ACCOUNT, "chat-1")
    deck.becomes("s1", READ)
    monkeypatch.setattr(ClaudeWorkerHost, "deliver", deliver)
    assert [chat.id for chat in deck.door.chats()] == ["web"]
    deck.send("m1", "to the new id", chat="web")
    deck.becomes("m1", READ)
    aliases = deck.door.saver.read("SELECT alias_chat_id, chat_id FROM chat_aliases")
    assert aliases == [(first, "web")]


def on_new_session(monkeypatch, deck: Deck, do) -> None:
    """What the web does between the start of a program and the runner's save of it."""
    deliver = ClaudeWorkerHost.deliver

    async def then(host, key, *args, **also):
        result = await deliver(host, key, *args, **also)
        await asyncio.to_thread(do, f"{ACCOUNT}:{result.session_id}")
        return result

    monkeypatch.setattr(ClaudeWorkerHost, "deliver", then)


def places(deck: Deck) -> list[tuple]:
    legs = "SELECT chat_id, position, session_key FROM chat_legs ORDER BY 1, 2"
    return deck.door.saver.read(legs)


@pytest.mark.parametrize("known", [True, False], ids=["a chat of the core", "no row in the core"])
@pytest.mark.parametrize("web", ["nothing", "seen first", "tied first", "tied after"])
def test_b2_a_move_goes_to_its_chat_whatever_the_web_saw(deck, monkeypatch, known, web):
    web_tables(deck)
    if known:
        deck.chat()
    old = f"{ACCOUNT}:s-c1"
    with_leg(deck, "c1", old)
    reserve(deck, "t1", old)
    db = Db(deck.folder / "deck.db")
    look = deck.door.saver
    if web == "seen first":
        # Another merged chat led to the one the web made; it must not lead to an address.
        def seen(session: str) -> None:
            with_leg(deck, "web", session)
            look.save(Step((Statement("INSERT INTO chat_aliases VALUES ('older', 'web')", (), 1),)))

        on_new_session(monkeypatch, deck, seen)
    elif web == "tied first":
        on_new_session(monkeypatch, deck, lambda session: db.tie_session("t1", session))
    deck.start()
    start(deck, session_token="t1")
    deck.becomes("s1", READ)
    chat = deck.door.chat("c1")
    now = f"{ACCOUNT}:{chat.session}"
    if web == "tied after":
        assert db.tie_session("t1", now) == "c1"
    db.close()
    assert [one.id for one in deck.door.chats()] == ["c1"]
    assert places(deck) == [("c1", 0, old), ("c1", 1, now)]
    assert look.read("SELECT chat_id FROM chats") == [("c1",)]
    aliases = look.read("SELECT alias_chat_id, chat_id FROM chat_aliases ORDER BY 1")
    assert aliases == ([("older", "c1"), ("web", "c1")] if web == "seen first" else [])
    assert [row[1] for row in deck.door.moves("c1")] == [old]


def test_b2_a_start_whose_records_disagree_ends_and_says_so(deck, monkeypatch):
    web_tables(deck)
    deck.chat()
    old = f"{ACCOUNT}:s-c1"
    with_leg(deck, "c1", old)
    reserve(deck, "t1", old)

    def went_on(session: str) -> None:
        with_leg(deck, "web", session)
        reserve(deck, "t2", session)

    on_new_session(monkeypatch, deck, went_on)
    deck.start()
    start(deck, session_token="t1")
    deck.becomes("s1", NOT_KNOWN)
    assert "belongs to chat web" in deck.door.send_of("s1").reason
    assert deck.door.chat("c1").session == "s-c1" and deck.door.chat("c1").moving_to is None
    assert len(places(deck)) == 2 and deck.door.moves("c1") == []


def test_b2_a_start_that_can_never_be_saved_stops_trying(deck, monkeypatch):
    web_tables(deck)
    tries = []

    def never(chats, session_key, **also):
        tries.append(session_key)
        nothing = Statement("UPDATE chats SET created_at = 'x' WHERE chat_id = 'none'", (), 1)
        return Tie("new", None, (nothing,))

    monkeypatch.setattr(CoreChats, "tie", never)
    deck.start()
    start(deck)
    deck.becomes("s1", NOT_KNOWN)
    assert len(tries) == 5 and "could not be saved" in deck.door.send_of("s1").reason


def test_b3_a_side_chat_is_a_chat_of_its_own(deck):
    deck.chat()
    deck.start()
    deck.send("m1", "main")
    deck.becomes("m1", READ)
    start(deck, fork=["s-c1", "line-1"], why="side chat")
    deck.becomes("s1", READ)
    main, side = sorted(deck.door.chats(), key=lambda chat: chat.id != "c1")
    assert main.session == "s-c1" and side.session != main.session
    assert moved(deck, side.id) == [(1, None, None, f"{ACCOUNT}:{side.session}", None, "side chat")]


def test_a_program_that_goes_on_in_a_new_session_by_itself_adds_a_move(deck):
    deck.chat()
    deck.start()
    deck.send("m1")
    deck.becomes("m1", READ)
    host = deck.hosts[-1]
    host._records["w-c1"].session_id = "s-new"
    for _ in range(2):
        deck._loop.call_soon_threadsafe(host.on_state_change, "w-c1")
        until(lambda: deck.door.chat("c1").session == "s-new")
    until(lambda: moved(deck, "c1"))
    assert moved(deck, "c1") == [(1, f"{ACCOUNT}:s-c1", None, f"{ACCOUNT}:s-new", 0, "new session")]


# --- pictures and files ------------------------------------------------------

PIXEL = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c63"
    "f8cfc0f01f00050001ff89993d1d0000000049454e44ae426082"
)


def test_b4_pictures_go_with_the_words_and_are_kept_by_the_core(deck):
    deck.chat()
    picture = deck.folder / "up.png"
    picture.write_bytes(PIXEL)
    deck.send("m1", "look", images=[picture])
    assert deck.send("m1", "look", images=[picture]).state == WAITING
    picture.unlink()
    assert deck.send("m1", "look", images=[picture]).state == WAITING, "its picture is gone now"
    deck.start()
    deck.becomes("m1", READ)
    assert json.loads((deck.folder / "c1/got").read_text())[1:] == ["look", 1]


def test_b4_a_message_whose_file_is_gone_is_not_sent_and_cannot_be_sent_again(deck):
    deck.chat()
    named = deck.folder / "notes.txt"
    named.write_text("one")
    deck.send("m1", f"read {named}", files=[named])
    named.write_text("two")
    with pytest.raises(OtherContent):
        deck.send("m1", f"read {named}", files=[named])
    named.unlink()
    deck.start()
    deck.becomes("m1", NOT_SENT)
    with pytest.raises(Refused):
        deck.door.send_again("m1")
    assert deck.door.dismiss("m1").state == records.DISMISSED and deck.got() == []


# --- nothing twice -----------------------------------------------------------


def test_b5_an_id_given_up_is_refused_when_it_comes_late(deck):
    deck.chat()
    assert deck.door.give_up("m1").state == CANCELLED
    with pytest.raises(Refused, match="given up"):
        deck.send("m1")
    deck.send("m2")
    assert deck.door.give_up("m2").state == CANCELLED, "it still waited"
    deck.start()
    deck.send("m3")
    deck.becomes("m3", READ)
    assert deck.door.give_up("m3").state == READ, "too late: it says how it stands"
    assert deck.got() == ["hello"]


def test_b5_the_database_allows_one_repeat_of_a_message(deck):
    deck.chat()
    deck.send("m1")
    late = "UPDATE core_sends SET state = 'not sent' WHERE id = 'm1'"
    deck.door.saver.save(Step((Statement(late, (), 1),)))
    again, _ = deck.door.send_again("m1")
    with pytest.raises(Refused):
        deck.send("other", again_of="m1")
    assert deck.door.send_again("m1")[0] == again
    with pytest.raises(sqlite3.IntegrityError), sqlite3.connect(deck.folder / "deck.db") as raw:
        raw.execute(
            "INSERT INTO core_sends (id, chat, sender, kind, fingerprint, again_of, state, format,"
            " created_at, deadline_at, changed_at) VALUES ('x','c1','me','message','','m1',"
            " 'waiting',1,1,1,1)"
        )


# --- answers -----------------------------------------------------------------


def asked(deck: Deck) -> dict:
    until(lambda: deck.door.chat("c1").question)
    return json.loads(deck.door.chat("c1").question)


def answers_got(folder) -> list[str]:
    """What came back to the question. An answer is READ once its program was handed it, a
    moment before the program has done anything with it."""
    path = folder / "answers"
    until(lambda: path.exists() and path.read_text().endswith("\n"), "the answer")
    return path.read_text().splitlines()


def test_b6_an_answer_given_while_no_runner_runs_reaches_its_question(deck):
    folder = deck.chat()
    (folder / "ask").touch()
    deck.start()
    deck.send("m1")
    question = asked(deck)["id"]
    deck.stop()
    said = {"answers": {"0": ["blue"]}, "decision": None}
    deck.door.answer("a1", chat="c1", sender="person", question=question, **said)
    assert deck.state("a1") == records.WAITING
    deck.start()
    deck.becomes("a1", READ)
    assert len(answers_got(folder)) == 1


def test_b6_an_answer_reaches_its_question_once_and_a_late_one_is_not_sent(deck):
    folder = deck.chat()
    (folder / "ask").touch()
    deck.start()
    deck.send("m1")
    question = asked(deck)["id"]
    answer = functools.partial(
        deck.door.answer, chat="c1", sender="person", answers={"0": ["blue"]}, decision=None
    )
    answer("a1", question=question)
    deck.becomes("a1", READ)
    assert answer("a1", question=question).state == READ
    answer("a2", question=question)
    deck.becomes("a2", NOT_SENT)
    (said,) = answers_got(folder)
    assert json.loads(said)["updatedInput"]["answers"] == {"Which one?": "blue"}
    assert deck.got() == ["hello"], "an answer never becomes a message"


# --- the private link --------------------------------------------------------


@pytest.fixture
def linked(deck, monkeypatch):
    """A deck whose runner answers on its private link; ``ask`` puts one request to it."""
    from agentdeck.core import runner

    monkeypatch.setenv("AGENTDECK_CODEX_SOCKET", f"{os.environ['XDG_RUNTIME_DIR']}/deck/today.sock")
    path = runner_socket_path()
    made = functools.partial(runner.Runner, link=asking.serve)
    monkeypatch.setattr("test_core.Runner", made)
    folder = deck.chat()
    deck.start()
    until(path.exists)

    def ask(method: str, where: str, **also) -> httpx.Response:
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=str(path)), base_url="http://runner"
        ) as client:
            return client.request(method, where, **also)

    assert path.stat().st_mode & 0o777 == 0o600
    yield deck, folder, ask
    deck.stop()
    assert not path.exists()


def test_the_link_outlives_a_restart_of_todays_program(linked):
    _, _, ask = linked
    todays = runtime_socket_path().parent
    todays.mkdir(exist_ok=True)
    before = ask("GET", "/claude/workers")
    shutil.rmtree(todays)  # as systemd does whenever that service stops
    after = ask("GET", "/claude/workers")
    assert after.status_code == before.status_code, "it still answers"


def test_b7_stop_ends_the_turn_it_names_and_no_other(linked):
    deck, folder, ask = linked
    (folder / "go").unlink()
    deck.send("m1")
    until(lambda: deck.door.chat("c1").working)
    until(lambda: json.loads(deck.door.chat("c1").view)["turn_open_at"])
    turn = json.loads(deck.door.chat("c1").view)["turn_open_at"]
    at = "/claude/accounts/test/interrupt"
    for wrong in ({"turn_open_at": turn - 1}, {"session_id": "another"}):
        refused = ask("POST", at, json={"key": "w-c1"} | wrong).json()
        assert not refused["accepted"] and "moved on" in refused["reason"]
    stopped = "SELECT stopped_by_person FROM core_chats"
    assert deck.door.saver.read(stopped) == [(0,)]
    named = {"key": "w-c1", "session_id": "s-c1", "turn_open_at": turn}
    # The turn ends while the stop is being saved: the next one is not taken for stopped.
    host, snapshot = deck.hosts[-1], deck.hosts[-1].snapshot_of

    def next_turn(keys):
        late = deck.door.saver.read(stopped) == [(1,)]
        return {
            k: v | ({"turn_open_at": turn + 1} if late else {}) for k, v in snapshot(keys).items()
        }

    host.snapshot_of = next_turn
    refused = ask("POST", at, json=named).json()
    host.snapshot_of = snapshot
    assert not refused["accepted"] and "moved on" in refused["reason"]
    assert deck.door.saver.read(stopped) == [(0,)] and deck.door.chat("c1").working
    assert ask("POST", at, json=named).json()["accepted"]
    until(lambda: deck.door.chat("c1").working is False)
    assert deck.door.saver.read(stopped) == [(1,)]


def test_b7_permissions_change_and_an_unknown_account_is_not_here(linked):
    deck, _, ask = linked
    at = "/claude/accounts/test/bypass-permissions"
    assert ask("POST", at, json={"key": "w-c1", "enabled": True}).json()["accepted"]
    until(lambda: json.loads(deck.door.chat("c1").view)["bypass_permissions"])
    assert ask("POST", at.replace("test", "other"), json={"key": "x"}).status_code == 503
    assert ask("GET", "/claude/accounts/test/workers").json()["workers"]["w-c1"]


def test_nothing_is_stopped_while_a_chat_is_given_a_message():
    async def both() -> list[str]:
        order, gate = [], asking.NoStops()

        async def stop():
            order.append("stop")

        async with gate.giving():
            with pytest.raises(RuntimeError, match="being given"):
                await gate.stopping(stop)
        await gate.stopping(stop)
        return order

    assert asyncio.run(both()) == ["stop"]


def test_b9_needs_you_names_a_resting_chat_whose_message_was_not_read_in_five_minutes(deck):
    folder = deck.chat()
    (folder / "deaf").touch()
    deck.start()
    deck.send("m1")
    deck.becomes("m1", records.TAKEN)
    until(lambda: deck.door.chat("c1").working is False)
    assert deck.door.unacknowledged() == {}
    earlier = Statement("UPDATE core_sends SET changed_at = ?", (time.time() - 301,), 1)
    deck.door.saver.save(Step((earlier,)))
    assert deck.door.unacknowledged()["c1"].id == "m1"


def test_a_folder_is_busy_while_a_chat_works_or_is_to_start_there(deck):
    folder = deck.chat()
    here = Statement("UPDATE core_chats SET folder = ?", (str(folder),), 1)
    deck.door.saver.save(Step((here,)))
    busy = functools.partial(records.busy_in, deck.door.saver)
    deck.start()
    (folder / "go").unlink()
    deck.send("m1")
    until(lambda: deck.door.chat("c1").working)
    until(lambda: busy(str(folder)))
    assert busy(str(folder.parent)) and not busy(str(folder) + "x")
    (folder / "go").touch()
    until(lambda: busy(str(folder)) is False)
    deck.stop()
    assert busy(str(folder)) is None, "no runner: not known"


def test_w1_a_lost_close_reply_is_still_closed(deck):
    deck.door.give_up("lost")
    assert deck.door.fates({"lost": time.time()})["lost"].state == CANCELLED


def test_w4_a_late_repeat_after_cancellation_finds_the_same_successor(deck):
    deck.chat()
    deck.send("old")
    deck.door.saver.save(Step((Statement("UPDATE core_sends SET state = 'not sent'", (), 1),)))
    new, _ = deck.door.send_again("old", seen=None)
    deck.door.cancel(new)
    found, result = deck.door.send_again("old", seen=None)
    assert found == new and result.state == CANCELLED
    assert deck.door.send_again("old", seen=new)[0] != new


def test_w7_dispatch_and_start_commit_together_and_missing_file_blocks_start(deck):
    path = deck.folder / "notes.txt"
    path.write_text("read me")
    with pytest.raises(Refused):
        start(deck, also=(Statement("UPDATE core_chats SET id=id WHERE 0", (), 1),), files=[path])
    assert deck.door.send_of("s1") is None
    start(deck, files=[path], text=f"read {path}")
    assert deck.door.send_of("s1").paths[1] == [str(path)]
    path.unlink()
    deck.start()
    deck.becomes("s1", NOT_SENT)
    assert deck.got("chat-1") == []


def test_w7_one_claim_two_callers_and_a_failed_insert(deck):
    from agentdeck.chats import Chats, Kind

    web_tables(deck)
    chats = Chats(deck.folder / "deck.db")
    try:
        chats.claim(Kind.CONTINUATION, "win", f"{ACCOUNT}:s-c1")
        dispatch = (chats.hand_over_statement("win"),)
        deck.door.give_up("closed")
        with pytest.raises(Refused, match="given up"):
            start(deck, "closed", session_token="win", also=dispatch)
        # A newer Run of the Work took over: Continue starts nothing beside it.
        db = Db(deck.folder / "deck.db")
        db.freeze_delivery_route(
            DeliveryRoute("d2", "f", "w", "run-2", "claude_code", "main", "s", WHEN)
        )
        db.close()
        outdated = (chats.hand_over_statement("win", newest_run=("w", "run-1")),)
        with pytest.raises(Refused, match="reservation"):
            start(deck, "win", session_token="win", also=outdated)
        assert not deck.door.send_of("win")
        dispatch = (chats.hand_over_statement("win", newest_run=("w", "run-2")),)
        for _ in range(2):
            assert start(deck, "win", session_token="win", also=dispatch).state == WAITING
        with pytest.raises(Refused, match="reservation"):
            start(deck, "lose", session_token="win", also=dispatch)
        assert not deck.door.send_of("lose")
        assert not chats.hand_over("win")
    finally:
        chats.close()
