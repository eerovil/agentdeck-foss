"""The new core's one message path (#6692); names follow Acceptance v1 on the issue.

The agent is ``fake_claude_cli.py`` under a real holder, so a runner that goes away and comes
back meets the same program again.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

import pytest

from agentdeck.core import records, runner
from agentdeck.core.connect import ClaudeChats
from agentdeck.core.door import (
    SENT_UNACKNOWLEDGED,
    Door,
    Fate,
    OtherContent,
    Refused,
    can_repeat,
    shown_words,
)
from agentdeck.core.records import (
    CANCELLED,
    DISMISSED,
    HANDING_OVER,
    NOT_KNOWN,
    NOT_SENT,
    READ,
    TAKEN,
    WAITING,
)
from agentdeck.core.runner import Runner
from agentdeck.models import Account
from agentdeck.providers.claude_code.held import kill_holder
from agentdeck.providers.claude_code.worker import ClaudeWorkerHost
from agentdeck.rule_shelf import Shelf
from agentdeck.saving import NotKnown, NotSaved, Statement, Step

ACCOUNT = "claude_code:test"


class Deck:
    """A database, one or more chats, and runners that come and go."""

    def __init__(self, folder: Path, monkeypatch) -> None:
        self.folder = folder
        self.door = Door(folder / "deck.db")
        self.door.saver.save(records.choose_mode(records.NEW))
        self.workers: list[dict] = []
        self.hosts: list[ClaudeChats] = []
        self._thread: threading.Thread | None = None
        self.boot = "boot-1"
        self.rules = None
        self.nudges = None
        self.connections = {ACCOUNT: self.connect}
        self.options: dict = {}  # of the connection to Claude
        bin_ = folder / "bin"
        bin_.mkdir()
        (bin_ / "claude").symlink_to(Path(__file__).with_name("fake_claude_cli.py"))
        monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")

        async def scope(host, key, token=None):
            return "", ["env"]  # a prefix that only runs what follows, as a scope would

        monkeypatch.setattr(ClaudeWorkerHost, "_memory_scope", scope)

    def chat(self, name: str = "c1") -> Path:
        """A chat that an earlier core started and that rests now. Returns its folder."""
        folder = self.folder / name
        folder.mkdir()
        (folder / "go").touch()
        session = f"s-{name}"
        self.workers.append(
            {"key": f"w-{name}", "cwd": str(folder), "session_id": session, "role": "primary"}
        )
        state = self.folder / "state"
        state.mkdir(exist_ok=True)
        (state / "test.json").write_text(json.dumps({"workers": self.workers}))
        self.door.saver.save(
            Step(
                (
                    Statement(
                        "INSERT INTO core_chats (id, account, worker_key, session, role)"
                        " VALUES (?, ?, ?, ?, 'primary')",
                        (name, ACCOUNT, f"w-{name}", session),
                        1,
                    ),
                )
            )
        )
        return folder

    def connect(self) -> ClaudeChats:
        host = ClaudeChats(
            Account(ACCOUNT, "claude_code", "test", self.folder / "claude"),
            state_dir=self.folder / "state",
            shelf=Shelf(self.folder / "rules"),
            set_strays_aside=True,
            **{"hold_processes": True} | self.options,
        )
        self.hosts.append(host)
        return host

    def start(self) -> None:
        """Run a runner in a thread, as the program of its own that it is."""
        runner = Runner(
            self.folder / "deck.db",
            self.connections,
            rules=self.rules,
            boot=self.boot,
            nudges=self.nudges,
        )

        async def run() -> None:
            self._loop, self._task = asyncio.get_running_loop(), asyncio.current_task()
            with contextlib.suppress(asyncio.CancelledError):
                await runner.run()

        self._thread = threading.Thread(target=asyncio.run, args=(run(),))
        self._thread.start()
        until(lambda: self.door.saver.read("SELECT 1 FROM core_joined"))

    def stop(self) -> None:
        if self._thread is not None:
            self._loop.call_soon_threadsafe(self._task.cancel)
            self._thread.join(10)
            assert not self._thread.is_alive()
            self._thread = None

    def kill_programs(self) -> None:
        """The agents' programs die, as if each had crashed. They are gone when this returns: a
        runner that starts while one is still dying sets its chat aside, and wakes nobody."""
        killed = tuple(self.hosts[-1]._holders.values())
        for info in killed:
            kill_holder(info)
        until(lambda: not any(info.alive() for info in killed), "the programs are gone")

    def send(self, send_id: str, text: str = "hello", chat: str = "c1", **also) -> Fate:
        return self.door.send(send_id, chat=chat, text=text, **({"sender": "me"} | also))

    def state(self, send_id: str) -> str:
        return self.door.fates({send_id: time.time()})[send_id].state

    def becomes(self, send_id: str, state: str) -> None:
        until(
            lambda: self.state(send_id) == state,
            send_id,
            lambda: self.door.fates({send_id: time.time()}),
        )

    def got(self, chat: str = "c1") -> list[str]:
        """The words of every message that reached the agent, copies too."""
        path = self.folder / chat / "got"
        lines = path.read_text().splitlines() if path.exists() else []
        return [json.loads(line)[1] for line in lines]


def until(met, what: str = "", now=lambda: "", within: float = 10.0) -> None:
    end = time.monotonic() + within
    while not met():
        assert time.monotonic() < end, f"timed out: {what} {now()}"
        time.sleep(0.005)


@pytest.fixture
def deck(tmp_path, monkeypatch):
    # Short, because the path of a Unix socket must stay under 108 bytes.
    sockets = tempfile.mkdtemp(prefix="core-")
    monkeypatch.setenv("XDG_RUNTIME_DIR", sockets)
    made = Deck(tmp_path, monkeypatch)
    yield made
    made.stop()
    for host in made.hosts:
        for info in host._holders.values():
            kill_holder(info)
    shutil.rmtree(sockets, ignore_errors=True)


# --- the path ----------------------------------------------------------------


def test_a1_a_message_to_a_resting_chat_is_read_once(deck):
    deck.chat()
    assert deck.door.chat("c1").working is None, "no runner has seen it: not known, not resting"
    deck.start()
    assert deck.door.chat("c1").working is False
    assert deck.send("m1", "hello") == Fate(WAITING)
    deck.becomes("m1", READ)
    assert deck.got() == ["hello"]
    send = records.send_by_id(deck.door.saver, "m1")
    assert Path(send.file).name == "s-c1.jsonl" and send.attempt == 1
    assert deck.door.open_sends("c1") == []


def test_a2_a9_messages_to_a_working_chat_join_and_are_each_proven_read(deck):
    folder = deck.chat()
    (folder / "go").unlink()
    deck.start()
    deck.send("m1", "work")
    deck.becomes("m1", READ)
    until(lambda: deck.door.chat("c1").working)
    for send_id in ("m2", "m3", "m4"):
        deck.send(send_id, "the same words")
        deck.becomes(send_id, TAKEN)
    assert [send.id for send in deck.door.open_sends("c1")] == ["m2", "m3", "m4"]
    (folder / "go").touch()
    for send_id in ("m2", "m3", "m4"):
        deck.becomes(send_id, READ)
    assert deck.got() == ["work"] + ["the same words"] * 3
    log = (deck.folder / "claude/projects/fake/s-c1.jsonl").read_text().splitlines()
    assert len(log) == 2, "the three were joined into one line"
    until(lambda: deck.door.chat("c1").working is False)


def test_a4_the_same_press_twice_is_one_message(deck):
    deck.chat()
    deck.chat("c2")
    assert deck.send("m1", "hello") == Fate(WAITING)
    assert deck.send("m1", "hello") == Fate(WAITING)
    with pytest.raises(OtherContent):
        deck.send("m1", "other words")
    with pytest.raises(OtherContent):
        deck.send("m1", "hello", chat="c2")
    deck.start()
    deck.becomes("m1", READ)
    assert deck.send("m1", "hello") == Fate(READ), "also long after"
    assert deck.got() == ["hello"]


def test_a5_messages_go_in_order_and_one_that_fails_stops_its_senders_next(deck, monkeypatch):
    deck.chat()
    for number, sender in enumerate(("me", "me", "another chat", "me")):
        deck.send(f"m{number}", f"text {number}", sender=sender)
    deliver = ClaudeWorkerHost.deliver

    async def full(host, key, text, **also):
        if text == "text 0":
            return await deliver(host, "no such worker", text, **also)
        return await deliver(host, key, text, **also)

    monkeypatch.setattr(ClaudeWorkerHost, "deliver", full)
    deck.start()
    deck.becomes("m2", READ)
    fates = deck.door.fates(dict.fromkeys(("m0", "m1", "m3"), time.time()))
    assert {fate.state for fate in fates.values()} == {NOT_SENT}
    assert "earlier message" in fates["m1"].reason and fates["m0"].reason
    assert deck.got() == ["text 2"]


# --- a runner that dies at each step -----------------------------------------


class Killed(BaseException):
    pass


@pytest.mark.parametrize(
    "step, ends",
    [
        ("saved the claim", READ),
        ("prepared", READ),
        ("written", READ),
        ("written, not recorded", READ),
        ("could not look", NOT_KNOWN),
    ],
)
def test_a6_a_runner_that_dies_while_handing_over_never_sends_twice(deck, monkeypatch, step, ends):
    deck.chat()
    deck.start()
    # A first message, so that the program runs and has a holder.
    deck.send("m0", "first")
    deck.becomes("m0", READ)
    deliver, write = ClaudeWorkerHost.deliver, ClaudeWorkerHost._write_user_message
    died = threading.Event()

    async def reads_no_log(*_):
        return False

    async def dies(*args, **also):
        # Only this piece of work ends here. A real death ends them all, so none goes on with m1.
        patch.setattr(Runner, "_start_lane", lambda *_: None)
        died.set()
        raise Killed

    async def dies_after_writing(*args, **also):
        await write(*args, **also)
        while "hello" not in deck.got():
            await asyncio.sleep(0.005)
        await dies()

    with monkeypatch.context() as patch:
        patch.setattr(Runner, "_check_read", reads_no_log)
        if step == "saved the claim":
            patch.setattr(ClaudeWorkerHost, "deliver", dies)
        elif step == "prepared":
            patch.setattr(ClaudeWorkerHost, "_write_user_message", dies)
        else:
            patch.setattr(ClaudeWorkerHost, "_write_user_message", dies_after_writing)
        if step != "written":
            # The proof in the log comes only later.
            (deck.folder / "c1/deaf").touch()
        deck.send("m1", "hello")
        assert died.wait(5)
        # Dead: what it would have tidied up while stopping does not happen.
        deck.stop()
    assert records.send_by_id(deck.door.saver, "m1").state == HANDING_OVER
    assert deliver is ClaudeWorkerHost.deliver
    if step == "could not look":
        ledger = next(iter(deck.hosts[-1]._holders.values())).ledger
        Path(ledger).unlink()
    if step in ("written, not recorded", "could not look"):
        until((deck.folder / "c1/unheard").exists, "passed over while deaf")
    (deck.folder / "c1/deaf").unlink(missing_ok=True)
    deck.send("m2", "after it")
    deck.start()
    deck.becomes("m2", READ)
    if step == "written, not recorded":
        # Its words never came into the log: handed over once, and shown as never acknowledged.
        assert deck.door.fates({"m1": 1.0})["m1"] == Fate(TAKEN)
    else:
        deck.becomes("m1", ends)
    assert deck.got() == ["first", "hello", "after it"]


def test_a6_a_message_waits_while_no_runner_runs_and_goes_when_one_comes(deck):
    folder = deck.chat()
    deck.send("m1")
    assert deck.state("m1") == WAITING
    (folder / "go").unlink()
    deck.start()
    deck.becomes("m1", READ)
    deck.stop()
    assert deck.door.chat("c1").working is None, "nobody is watching it now"
    deck.send("m2", "meanwhile")
    deck.start()
    assert deck.door.chat("c1").working is True, "the turn went on without a runner"
    (folder / "go").touch()
    deck.becomes("m2", READ)
    assert deck.got() == ["hello", "meanwhile"]


def test_a7_after_the_computer_stopped_a_half_handed_message_is_not_known(deck, monkeypatch):
    deck.chat()
    died = threading.Event()

    async def dies(*args, **also):
        died.set()
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(ClaudeWorkerHost, "deliver", dies)
        deck.start()
        deck.send("m1")
        assert died.wait(5)
        deck.stop()
    deck.boot = "boot-2"
    deck.start()
    deck.becomes("m1", NOT_KNOWN)
    assert deck.got() == []
    # The person decides: a new message with the same words, and the old one stays as it is.
    assert deck.door.send_again("m1") == ("m1:again", Fate(WAITING))
    deck.becomes("m1:again", READ)
    assert deck.state("m1") == NOT_KNOWN and deck.got() == ["hello"]
    assert deck.door.send_again("m1") == ("m1:again", Fate(READ)), "pressed late: no third one"


def test_the_core_says_once_that_an_account_is_back(deck, monkeypatch):
    monkeypatch.setattr(runner, "ALIVE_EVERY_S", 0.01)
    saver = deck.door.saver

    def moved(after):
        return saver.moved_since(after, ("core_account",))

    _, before = moved(0)
    deck.chat()
    deck.start()
    ((_, account, told),), _ = moved(before)
    assert account == ACCOUNT
    first = saver.read("SELECT alive_at FROM core_joined")
    until(lambda: saver.read("SELECT alive_at FROM core_joined") != first)
    assert moved(told)[0] == []
    deck.stop()
    assert [item.key for item in moved(told)[0]] == [ACCOUNT]
    assert saver.read("SELECT 1 FROM core_joined") == []


def test_late_proof_turns_not_known_into_read_and_cancels_the_waiting_repeat(deck):
    deck.chat()
    deck.send("m1")
    send = records.send_by_id(deck.door.saver, "m1")
    log = deck.folder / "claude/projects/fake/s-c1.jsonl"
    log.parent.mkdir(parents=True)
    given = records.provider_id("m1")
    move = records.move(send, NOT_KNOWN, provider_id=given, file=str(log), place=0)
    deck.door.saver.save(Step((move,)))
    log.write_text(json.dumps({"type": "user", "uuid": given, "message": {}}) + "\n")
    deck.door.send_again("m1")
    # The repeat failed and was repeated too: the first one's proof stops that as well.
    repeat = records.send_by_id(deck.door.saver, "m1:again")
    deck.door.saver.save(Step((records.move(repeat, NOT_SENT),)))
    assert deck.door.send_again("m1:again")[0] == "m1:again:again"
    deck.start()
    deck.becomes("m1:again:again", CANCELLED)
    assert deck.state("m1") == READ and deck.got() == []


def test_a_repeat_waits_while_the_log_that_could_stop_it_cannot_be_read(deck):
    deck.chat()
    deck.chat("c2")
    deck.send("m1")
    send = records.send_by_id(deck.door.saver, "m1")
    log = deck.folder / "gone.jsonl"
    move = records.move(send, NOT_KNOWN, provider_id="p", file=str(log), place=0)
    deck.door.saver.save(Step((move,)))
    deck.door.send_again("m1")
    deck.start()
    deck.send("other", chat="c2")
    deck.becomes("other", READ)
    assert deck.state("m1:again") == WAITING
    log.touch()
    deck.send("ring", chat="c2")
    deck.becomes("m1:again", READ)


def test_proof_that_comes_before_the_connections_answer_is_kept(deck, monkeypatch):
    deck.chat()
    deliver, move, states = ClaudeWorkerHost.deliver, records.move, []

    async def answers_late(host, key, text, **also):
        result = await deliver(host, key, text, **also)
        send = records.send_by_id(deck.door.saver, text)
        await asyncio.to_thread(deck.door.saver.save, Step((move(send, READ),)))
        return result

    def noted(send, to, *more, **also):
        states.append((send.id, to))
        return move(send, to, *more, **also)

    monkeypatch.setattr(ClaudeWorkerHost, "deliver", answers_late)
    monkeypatch.setattr(records, "move", noted)
    deck.start()
    for send_id in ("m1", "m2"):
        deck.send(send_id, send_id)
        deck.becomes(send_id, READ)
    until(lambda: ("m2", HANDING_OVER) in states)
    assert ("m1", TAKEN) not in states and deck.state("m1") == READ, states


# --- what the person can do, and what they are told --------------------------


def test_a8_only_a_waiting_message_can_be_cancelled(deck):
    deck.chat()
    deck.send("m1")
    seen = records.send_by_id(deck.door.saver, "m1")
    assert deck.door.cancel("m1") == Fate(CANCELLED)
    # A runner that read the row before that loses.
    assert not records.moved(deck.door.saver, Step((records.move(seen, HANDING_OVER),)))
    deck.send("m2")
    seen = records.send_by_id(deck.door.saver, "m2")
    assert records.moved(deck.door.saver, Step((records.move(seen, HANDING_OVER),)))
    assert deck.door.cancel("m2") == Fate(HANDING_OVER), "too late, and it says so"
    seen = records.send_by_id(deck.door.saver, "m2")
    assert records.moved(deck.door.saver, Step((records.move(seen, TAKEN),)))
    assert deck.door.dismiss("m2") == Fate(TAKEN), "the agent has it"
    with pytest.raises(Refused, match="taken"):
        deck.door.send_again("m2")


def test_a10_a_message_never_acknowledged_says_so_and_can_be_dismissed(deck):
    folder = deck.chat()
    (folder / "deaf").touch()
    deck.start()
    deck.send("m1")
    deck.becomes("m1", TAKEN)
    (send,) = deck.door.open_sends("c1")
    assert shown_words(send, working=False) == "Sent; waiting for the agent to read it"
    late = records.move(send, TAKEN)
    old = (*late.values[:2], time.time() - 61, *late.values[3:])
    deck.door.saver.save(Step((Statement(late.sql, old, 1),)))
    (send,) = deck.door.open_sends("c1")
    assert shown_words(send, working=False) == SENT_UNACKNOWLEDGED
    assert "not read it yet" in shown_words(send, working=True)
    assert "no contact" in shown_words(send, working=None)
    assert [can_repeat(send, working=now) for now in (False, True, None)] == [True, False, False]
    until(lambda: deck.door.chat("c1").working is False)
    assert deck.door.dismiss("m1") == Fate(DISMISSED)
    assert deck.door.open_sends("c1") == [] and deck.got() == ["hello"]


def test_a11_a_message_that_waited_half_an_hour_is_not_sent(deck):
    deck.chat()
    deck.send("m1")
    deck.door.saver.save(
        Step((Statement("UPDATE core_sends SET deadline_at = ?", (time.time() - 1,), 1),))
    )
    # Nobody but the asker looks: no runner runs.
    assert deck.state("m1") == NOT_SENT
    (send,) = deck.door.open_sends("c1")
    assert "waited too long" in shown_words(send, working=None)


def test_a15_fates_tell_missing_from_not_known_and_words_go_after_a_day(deck):
    deck.chat()
    now, day = time.time(), 24 * 3600
    deck.send("m1", "words")
    deck.send("open", "kept")
    deck.door.cancel("m1")
    fates = deck.door.fates({"m1": now, "never": now, "ancient": now - 31 * day, "undated": None})
    assert [fate.state for fate in fates.values()] == [
        CANCELLED, "never seen", NOT_KNOWN, NOT_KNOWN,
    ]  # fmt: skip
    with pytest.raises(ValueError):
        deck.door.fates(dict.fromkeys(map(str, range(101)), now))
    deck.door.saver.save(records.clean(now + day + 60))
    assert records.send_by_id(deck.door.saver, "m1").text is None
    assert records.send_by_id(deck.door.saver, "open").text == "kept"
    with pytest.raises(Refused, match="no longer kept"):
        deck.door.send_again("m1")
    deck.door.saver.save(records.clean(now + 31 * day))
    assert records.send_by_id(deck.door.saver, "m1") is None
    assert records.send_by_id(deck.door.saver, "open") is not None, "unsettled ones stay"


def test_a_row_of_a_newer_deck_is_left_alone(deck):
    """The web part can be newer than the runner, or come back older after a failed deploy."""
    deck.chat()
    deck.chat("c2")
    deck.send("m1")
    newer = Statement("UPDATE core_sends SET format = 99, deadline_at = 1", (), 1)
    deck.door.saver.save(Step((newer,)))
    assert deck.door.cancel("m1") == Fate(WAITING)
    deck.start()
    deck.send("m2", chat="c2")
    deck.becomes("m2", READ)
    assert deck.state("m1") == WAITING and deck.got() == []


def test_the_door_refuses_what_the_new_core_cannot_do_and_saves_nothing(deck):
    deck.chat()
    deck.door.saver.save(
        Step(
            (
                Statement(
                    "INSERT INTO core_chats (id, account, session) VALUES ('x', 'codex:a', 's')",
                    (),
                    1,
                ),
            )
        )
    )
    refused = ["/secret NAME=value", " ", "Stuck?"]
    for chat, text in (("x", "hi"), ("nobody", "hi"), *(("c1", text) for text in refused)):
        with pytest.raises(Refused):
            deck.send("m1", text, chat)
    deck.door.saver.save(records.choose_mode(records.OLD))
    with pytest.raises(Refused, match="not in use"):
        deck.send("m1")
    assert records.sends(deck.door.saver, "1") == []


def test_a_lost_answer_to_a_save_is_looked_up_and_never_guessed(deck, monkeypatch):
    deck.chat()
    save = deck.door.saver.save

    def lost(step):
        save(step)
        raise NotKnown("the disk did not answer")

    monkeypatch.setattr(deck.door.saver, "save", lost)
    assert deck.send("m1") == Fate(WAITING), "the row is there"

    def failed(step):
        raise NotKnown("the disk did not answer")

    monkeypatch.setattr(deck.door.saver, "save", failed)
    with pytest.raises(NotKnown):
        deck.send("m2")

    def full(step):
        raise NotSaved("the disk is full")

    monkeypatch.setattr(deck.door.saver, "save", full)
    with pytest.raises(Refused, match="could not be saved"):
        deck.send("m2")


# --- the rules in front of a message -----------------------------------------


def test_rules_go_in_front_and_hear_only_of_what_was_not_written(deck, monkeypatch):
    class Rules:
        asked: list = []
        told: list = []

        def ask(self, send_id, chat, log, words):
            self.asked.append((send_id, chat.session, words))
            if send_id == "slow":
                time.sleep(0.3)
            return "RULES\n\n"

        def refused(self, send_id):
            self.told.append(send_id)

    monkeypatch.setattr("agentdeck.core.runner.RULES_WITHIN_S", 0.05)
    deck.rules = Rules()
    deck.chat()
    deck.start()
    for send_id, text in (("m1", "hello"), ("slow", "late rules"), ("m2", "/compact")):
        deck.send(send_id, text)
        deck.becomes(send_id, READ)
    assert deck.got() == ["RULES\n\nhello", "late rules", "/compact"]
    assert deck.rules.asked == [("m1", "s-c1", "hello"), ("slow", "s-c1", "late rules")]
    assert deck.rules.told == []
    monkeypatch.setattr(ClaudeWorkerHost, "deliver", lambda *args, **also: 1 / 0)
    deck.send("m3")
    deck.becomes("m3", NOT_SENT)
    until(lambda: deck.rules.told == ["m3"])


def test_only_the_chats_that_moved_are_read_again(deck, monkeypatch):
    """The web asks after every save: with thousands of old chats, reading them all stood in
    the way of every page (#6682)."""
    door, seen = deck.door, []
    for name in ("c1", "c2", "c3"):
        deck.chat(name)

    def change(name):
        said = Statement(
            "UPDATE core_chats SET view = '{}', known = known + 1 WHERE id = ?", (name,), 1
        )
        door.saver.save(Step((said,)))

    for name in ("c1", "c2", "c3"):
        change(name)
    chats, moved, number = door.chats_moved(ACCOUNT, 0)
    assert {chat.id for chat in chats} == moved == {"c1", "c2", "c3"}
    assert door.chats_moved(ACCOUNT, number)[:2] == ([], set())
    change("c2")
    read = door.saver.read
    monkeypatch.setattr(door.saver, "read", lambda *asked: seen.append(read(*asked)) or seen[-1])
    chats, moved, _ = door.chats_moved(ACCOUNT, number)
    assert [chat.id for chat in chats] == ["c2"] and moved == {"c2"}
    assert [len(rows) for rows in seen] == [1, 1], "the other chats were read too"
    chats, moved, _ = door.chats_moved("claude_code:other", number)
    assert (chats, moved) == ([], {"c2"}), "one that went to another account is still told"
