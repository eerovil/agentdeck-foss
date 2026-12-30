"""Taking today's chats and unsettled messages into the new core, and back (#6692, A13; #6694)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from agentdeck.config import AccountConfig, AppConfig
from agentdeck.core import command, importing, records
from agentdeck.core.door import Door, Fate
from agentdeck.core.ownership import AgentsLock, saved_mode
from agentdeck.db import Db
from agentdeck.providers.claude_code.held import HolderInfo, HolderStore, process_start
from agentdeck.saving import SaveError, Saver, Statement, Step
from agentdeck.voice_lines import VOICE_LINE

ACCOUNT = "claude_code:test"


class Old:
    """Today's records: the database's tables and a folder of worker files."""

    def __init__(self, folder: Path, monkeypatch) -> None:
        self.folder = folder
        self.database = folder / "deck.db"
        Db(self.database).close()  # the real tables
        self.conn = sqlite3.connect(self.database)
        self.workers: list[dict] = []
        (folder / "state").mkdir()
        settings = {
            "history": {"db_path": str(self.database)},
            "claude_workers": {"enabled": True, "state_dir": str(folder / "state")},
            "accounts": [
                {"provider": "claude_code", "label": "test", "config_dir": str(folder / "claude")},
                {"provider": "codex", "label": "test", "config_dir": str(folder / "codex")},
            ],
        }
        self.config = AppConfig.model_validate(settings)
        monkeypatch.setattr(command, "load_config", lambda path: self.config)

    def chat(self, name: str, *sessions: str, added: str = "2026-12-01T00:00:00+00:00") -> None:
        for position, session in enumerate(sessions):
            row = (name, position, session, added)
            self.conn.execute("INSERT INTO chat_legs VALUES (?, ?, ?, ?)", row)
        self.conn.commit()

    def worker(self, name: str, **also) -> None:
        row = {"key": f"w-{name}", "cwd": "/x", "session_id": f"s-{name}", "role": "primary"}
        self.workers.append(row | also)
        (self.folder / "state/test.json").write_text(json.dumps({"workers": self.workers}))

    def held(self, name: str, chat: str, state: str, hold: str | None, files=None) -> None:
        at = "2026-12-20T00:00:00+00:00"
        self.conn.execute(
            "INSERT INTO scheduled_messages (id, chat_id, message, due_at, created_at, state,"
            " updated_at, hold_reason, attachments)"
            " VALUES (?, ?, 'secret words', ?, ?, ?, ?, ?, ?)",
            (name, chat, at, at, state, at, hold, files),
        )
        self.conn.commit()

    def sources(self) -> list[str]:
        """A print of everything that the import reads."""
        files = sorted(path for path in (self.folder / "state").rglob("*") if path.is_file())
        prints = [hashlib.sha256(path.read_bytes()).hexdigest() for path in files]
        rows = [
            str(self.conn.execute(f"SELECT * FROM {table}").fetchall())
            for table in ("chat_legs", "scheduled_messages", "dismissed_deliveries")
        ]
        return prints + rows


@pytest.fixture
def old(tmp_path, monkeypatch):
    made = Old(tmp_path, monkeypatch)
    yield made
    made.conn.close()


def _rows(door: Door) -> list:
    chats = door.saver.read("SELECT * FROM core_chats ORDER BY id")
    # In the order they would go; the numbers themselves go on counting.
    sends = records.sends(door.saver, "1 ORDER BY number")
    return [chats, [replace(send, number=place) for place, send in enumerate(sends)]]


def test_a13_chats_and_messages_come_over_and_a_second_import_gives_the_same(old):
    now = time.time()
    old.chat("resting", f"{ACCOUNT}:s-a")
    old.chat("codex", "codex:test:t1")
    old.chat("not ours", f"{ACCOUNT}:s-elsewhere")
    receipts = {
        "delivered": {"action": "queued", "at": now},
        "refused": {"action": "rejected", "accepted": False, "reason": "full", "at": now},
        "unsure": {"at": now - 40 * 86400},
        "seen to": {"at": now},
        "long ago": {"action": "queued", "at": now - 2 * 86400},
    }
    old.worker("a", session_token="t", model="m", deliveries=receipts, last_result_at=now - 5)
    old.conn.execute(
        "INSERT INTO dismissed_deliveries VALUES ('seen to', ?, 'x')", (f"{ACCOUNT}:s-a",)
    )
    old.held("held", "resting", "scheduled", "runtime")
    old.held("after a limit", "resting", "scheduled", "quota:x:1")
    old.held("memory", "resting", "scheduled", "memory:x")
    # The connection knows more of these than the list they waited in.
    for name in ("delivered", "unsure", "long ago"):
        old.held(name, "resting", "dispatching", "runtime")
    old.held("half", "resting", "dispatching", None)
    old.held("plain wake", "resting", "scheduled", None)
    before = old.sources()

    door = Door(old.database)
    found = importing.gather(old.config)
    assert found.unplaced == [] == found.unreadable
    door.saver.save(importing.chosen(found))
    first = _rows(door)
    door.saver.save(importing.chosen(importing.gather(old.config)))
    assert _rows(door) == first
    assert old.sources() == before, "it only read them"
    # The connection keeps what this core handed over under the id that Claude got.
    receipts[records.provider_id("delivered")] = {"action": "queued", "at": now}
    old.worker("b", deliveries=receipts)
    door.saver.save(importing.chosen(importing.gather(old.config)))
    assert _rows(door)[1] == first[1]

    chat = door.chat("resting")
    assert (chat.worker_key, chat.session, chat.token) == ("w-a", "s-a", "t")
    assert chat.working is None, "nobody has seen it yet"
    assert door.chat("not ours") is None and door.chat("codex").worker_key is None
    states = {send.id: (send.state, send.text) for send in first[1]}
    assert states == {
        "delivered": ("read", None),
        "refused": ("not sent", None),
        "unsure": ("not known", "secret words"),
        "seen to": ("dismissed", None),
        # Kept as long as any row, so that its id is still known.
        "long ago": ("read", None),
        "half": ("not known", "secret words"),
    }


def test_c1_a_codex_chat_of_the_deck_comes_over_with_what_it_takes_to_write_to_it(old):
    ours, another = "019b0000-0000-7000-8000-00000000000a", "019b0000-0000-7000-8000-00000000000b"
    root = old.folder / "codex"
    old.config.accounts.append(AccountConfig(provider="codex", label="test", config_dir=str(root)))
    folder = root / "sessions/2026/12/01"
    folder.mkdir(parents=True)
    for thread, origin in ((ours, "agentdeck"), (another, "codex_cli")):
        meta = {"type": "session_meta", "payload": {"originator": origin, "cwd": "/x"}}
        log = folder / f"rollout-2026-12-01T00-00-00-{thread}.jsonl"
        log.write_text(json.dumps(meta) + "\n")
        old.chat(origin, f"codex:test:{thread}")
    key = f"codex:test:{ours}"
    for number, token in enumerate(("first", "second")):
        row = (token, key, f"2026-12-0{number + 1}")
        old.conn.execute("INSERT INTO session_tokens VALUES (?, ?, ?)", row)
    old.conn.execute("INSERT INTO session_roles VALUES (?, 'delegated')", (key,))
    old.conn.commit()
    door = Door(old.database)
    door.saver.save(importing.chosen(importing.gather(old.config)))
    chat = door.chat("agentdeck")
    assert (chat.worker_key, chat.session, chat.folder) == (ours, ours, "/x")
    assert (chat.token, chat.role) == ("first", "delegated")
    assert door.chat("codex_cli").worker_key is None, "a person's own; the deck only shows it"


def test_a13_a_chat_that_went_on_in_a_new_session_keeps_the_one_that_works(old):
    now = time.time()
    old.chat("went back", f"{ACCOUNT}:s-a", f"{ACCOUNT}:s-b")
    old.worker("a", last_delivery_at=now)
    old.worker("b", last_delivery_at=now - 100)
    (chat,) = importing.gather(old.config).chats
    assert chat["session"] == "s-a"


def test_a13_a_chat_with_a_codex_session_works_where_work_was_last_done(old):
    now = time.time()
    logs = old.folder / "codex/sessions/2026/12/20"
    logs.mkdir(parents=True)
    for name, claude, codex in (("back", now, now - 50), ("stays", now - 50, now)):
        thread = f"{name:0>36}"  # as long as Codex's own ids
        old.chat(name, f"{ACCOUNT}:s-{name}", f"codex:test:{thread}")
        old.worker(name, last_result_at=claude)
        log = logs / f"rollout-2026-12-20T00-00-00-{thread}.jsonl"
        log.touch()
        os.utime(log, (codex, codex))
    chats = {chat["id"]: chat for chat in importing.gather(old.config).chats}
    assert (chats["back"]["account"], chats["back"]["session"]) == (ACCOUNT, "s-back")
    stays = chats["stays"]
    assert (stays["account"], stays["session"]) == ("codex:test", f"{'stays':0>36}")
    assert "worker_key" not in chats["stays"]


def test_a13_what_has_no_place_is_listed_without_words_and_stays_where_it_is(old, capsys):
    old.worker("lost", deliveries={"unsure": {"at": time.time()}})
    old.held("orphan", "nobody", "scheduled", "runtime")
    me = os.getpid()
    info = HolderInfo(socket="", log="", exit="", pid=me, pid_start=process_start(me))
    HolderStore(old.folder / "state/test.holders.json").save({"stray": info})
    before = old.sources()

    assert command.main(["use", "new"]) == 0
    told = capsys.readouterr().out
    for part in ("w-lost", "unsure", "stray"):
        assert part in told
    assert "secret words" not in told
    assert old.sources() == before
    # A file nobody can read may hold a working chat: that does stop the change.
    assert command.main(["use", "old"]) == 0
    (old.folder / "state/test.json").write_text("half a fi")
    assert command.main(["use", "new"]) == 1
    assert saved_mode(old.database) == records.OLD


def test_choosing_the_core_imports_first_and_waits_for_nobody(old, capsys):
    old.chat("resting", f"{ACCOUNT}:s-a")
    old.worker("a", deliveries={"m1": {"action": "queued", "at": time.time()}})
    running = AgentsLock(old.database)
    running.take(wait=False)
    assert command.main(["use", "new"]) == 1
    assert "Stop it first" in capsys.readouterr().out
    running.release()

    assert command.main(["use", "new"]) == 0
    door = Door(old.database)
    assert records.mode(door.saver) == records.NEW
    # A press that today's core delivered is answered, never sent again.
    fate = Fate(records.READ, importing.OLD_CORE_DELIVERED)
    assert door.send("m1", chat="resting", sender="person", text="hello") == fate
    assert command.main(["show"]) == 0


def test_b11_going_back_and_there_again_sends_nothing_twice(old, capsys, tmp_path):
    """Between the two, today's core hands over what waited; its receipts say so."""
    old.chat("resting", f"{ACCOUNT}:s-a")
    old.worker("a")
    assert command.main(["use", "new"]) == 0
    door = Door(old.database)
    picture = tmp_path / "a.png"
    picture.write_bytes(b"png")
    door.send("waits", chat="resting", sender="person", text="secret words", images=[picture])
    door.send("waits too", chat="resting", sender="person", text="more words")
    for name in ("cut", "unsure", "taken"):
        door.send(name, chat="resting", sender="person", text=name)
    door.answer("answer", chat="resting", sender="person", question="q", answers={}, decision=None)
    states = {"cut": "handing over", "unsure": "not known", "taken": "taken"}
    put = "UPDATE core_sends SET state = ? WHERE id = ?"
    door.saver.save(Step(tuple(Statement(put, (to, name), 1) for name, to in states.items())))
    capsys.readouterr()

    assert command.main(["use", "old"]) == 0
    told = capsys.readouterr().out
    for part in (
        "today's core: message waits",
        "not sent: answer",
        "message cut",
        "message unsure",
    ):
        assert part in told
    assert "secret words" not in told
    assert saved_mode(old.database) == records.OLD
    held = Db(old.database)
    waits, too = held.load_visible_scheduled_messages("resting")
    held.close()
    assert (waits.id, waits.text, too.id) == ("waits", "secret words", "waits too")
    assert waits.held_for_runtime and waits.attachments[0].path.read_bytes() == b"png"
    assert door.send_of("waits") is None, "one core has it"
    assert door.send_of("answer").state == records.NOT_SENT
    assert door.send_of("cut").state == records.NOT_KNOWN
    assert command.main(["use", "old"]) == 0  # asked again it changes nothing
    assert "already" in capsys.readouterr().out

    # Today's core sends one, still holds the other, and moves the chat on.
    now = time.time()
    done = {name: {"action": "queued", "at": now} for name in ("waits", "taken", "unsure")}
    old.workers.clear()
    old.worker("a", session_id="s-b", deliveries=done)
    old.conn.execute("UPDATE scheduled_messages SET state = 'delivered' WHERE id = 'waits'")
    old.conn.execute("INSERT INTO chat_legs VALUES ('resting', 1, ?, 'x')", (f"{ACCOUNT}:s-b",))
    old.conn.commit()
    assert command.main(["use", "new"]) == 0
    assert door.chat("resting").session == "s-b"
    (move,) = door.moves("resting")
    assert (move[1], move[3]) == (f"{ACCOUNT}:s-a", f"{ACCOUNT}:s-b")
    again = door.send("waits", chat="resting", sender="person", text="secret words")
    assert again == Fate(records.READ, importing.OLD_CORE_DELIVERED)
    assert door.send_of("taken").state == door.send_of("unsure").state == records.READ
    assert door.send_of("cut").state == records.NOT_KNOWN, "nobody ever learned it"
    # The other goes on through the door, by the list that holds it.
    assert (
        door.send("waits too", chat="resting", sender="deck", text="more words").state == "waiting"
    )


def test_b11_a_change_that_is_cut_leaves_the_core_that_was(old, monkeypatch):
    old.chat("resting", f"{ACCOUNT}:s-a")
    old.worker("a")
    assert command.main(["use", "new"]) == 0
    door = Door(old.database)
    door.send("waits", chat="resting", sender="person", text="hello")
    real = Saver.save

    def cut(self, step):
        broken = Statement("INSERT INTO core_mode VALUES (0, 'both')", (), 1)
        return real(self, replace(step, statements=(*step.statements, broken)))

    monkeypatch.setattr(Saver, "save", cut)
    with pytest.raises(SaveError):
        command.main(["use", "old"])
    assert saved_mode(old.database) == records.NEW
    assert door.send_of("waits").state == records.WAITING
    assert old.conn.execute("SELECT count(*) FROM scheduled_messages").fetchone() == (0,)


@pytest.mark.parametrize(
    "state,chat,extra",
    [
        ("delivered", "resting", ""),
        ("dispatching", "another", ""),
        ("dispatching", "resting", " unrelated"),
    ],
)
def test_handback_cannot_revive_an_unrelated_delivery(old, state, chat, extra):
    old.chat("resting", f"{ACCOUNT}:s-a")
    old.worker("a")
    assert command.main(["use", "new"]) == 0
    door = Door(old.database)
    door.send("same", chat="resting", sender="person", text="secret words" + extra)
    old.held("same", chat, state, None)
    old.conn.execute("UPDATE scheduled_messages SET sent_at=updated_at")
    old.conn.commit()
    with pytest.raises(SaveError):
        command.main(["use", "old"])
    assert saved_mode(old.database) == records.NEW
    assert door.send_of("same").state == records.WAITING
    assert old.conn.execute("SELECT state FROM scheduled_messages").fetchone() == (state,)


@pytest.mark.parametrize(
    "stored, handed",
    [
        ("secret words", "secret words"),
        ("secret words\n", "secret words"),
        ("secret words", f"secret words\n\n{VOICE_LINE}"),
    ],
    ids=["unchanged", "trimmed", "voice"],
)
def test_handback_returns_the_schedulers_own_handoff(old, stored, handed):
    old.chat("resting", f"{ACCOUNT}:s-a")
    old.worker("a")
    assert command.main(["use", "new"]) == 0
    door = Door(old.database)
    door.send("same", chat="resting", sender="person", text=handed)
    old.held("same", "resting", "delivered", None)
    old.conn.execute(
        "UPDATE scheduled_messages SET message=?, sent_at='2000-01-01', updated_at='2100-01-01'",
        (stored,),
    )
    old.conn.commit()
    assert command.main(["use", "old"]) == 0
    assert old.conn.execute("SELECT id, message, sent_at FROM scheduled_messages").fetchall() == [
        ("same", stored, None)
    ]
