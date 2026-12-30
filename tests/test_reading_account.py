"""How Reading finds and follows one account's files (#6720); names follow Acceptance there."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import runpy
import shutil
import signal
import sqlite3
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import agentdeck.reading
from agentdeck.reading import CLAUDE, CODEX, CouldNotRead, Reading, keep_path
from agentdeck.reading import account as account_module
from agentdeck.reading import on as on_module

OLD = time.time() - 30 * 86400
needs_refusal = pytest.mark.skipif(os.geteuid() == 0, reason="root is refused nothing")


def user(text: str) -> str:
    message = {"role": "user", "content": text}
    stamp = "2026-12-01T10:00:00Z"
    return json.dumps({"type": "user", "timestamp": stamp, "message": message}) + "\n"


def codex(id: str, *prompts: str, **meta) -> str:
    said = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]}
        for prompt in prompts
    ]
    lines = [{"type": "session_meta", "payload": {"id": id, "cwd": "/work", **meta}}]
    lines += [{"type": "response_item", "payload": payload} for payload in said]
    return "".join(json.dumps(line) + "\n" for line in lines)


class Account:
    """One made-up account folder, and the readings of it by one deck after another."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.keep = folder / "account", folder / "deck.db.main.reading"
        self.projects = self.folder / "projects"
        self.projects.mkdir(parents=True)

    def write(self, where: str, text: str, *, old: bool = False) -> Path:
        path = self.folder / where
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if old:
            os.utime(path, (OLD, OLD))
        return path

    def write_again(self, where: str, text: str) -> Path:
        """At a time of its own: the clock of files is coarse, and two quick writes of the
        same length can get the same time from it, which looks like no change at all."""
        path = self.write(where, text)
        now = time.time_ns()
        os.utime(path, ns=(now, now))
        return path

    def start(self, program=CLAUDE, **how) -> Reading:
        reading = Reading(program, self.folder, self.keep, **how)
        reading.look()
        return reading


@pytest.fixture
def account(tmp_path):
    made = Account(tmp_path)
    yield made
    for folder, inside, _ in os.walk(tmp_path):  # a refused one is opened before it is entered
        for name in inside:
            os.chmod(os.path.join(folder, name), 0o700)


@pytest.fixture
def lines_read(monkeypatch) -> list[tuple[frozenset[str], int]]:
    """For each line that is read: the facts it was shown to, and its number."""
    shown = []
    real = on_module._Wanted.read

    def read(self, raw, place, number, helper, hidden):
        real(self, raw, place, number, helper, hidden)
        shown.append((frozenset(one.fact.name for one in self._active), number))

    monkeypatch.setattr(on_module._Wanted, "read", read)
    return shown


def prompt(reading: Reading, id: str) -> str | None:
    found = reading.conversation(id)
    assert found and found.facts
    return found.facts.talk.prompt


def test_r1_a_new_start_reads_only_what_is_new(account, lines_read):
    path = account.write("projects/p/a.jsonl", user("One"))
    account.write("projects/p/b.jsonl", user("Still"))
    account.write("projects/p/a/subagents/h.jsonl", user("Look"))
    first = account.start()
    assert first.conversation("h").parent_id == "a"
    assert first.conversation("h").opening.kind == "helper"
    lines_read.clear()
    assert account.start().conversations() == first.conversations()
    assert lines_read == []
    with path.open("a") as file:
        file.write(user("Two"))
    assert prompt(account.start(), "a") == "Two"
    assert [number for _, number in lines_read] == [2]


def test_r2_a_half_written_line_over_64_kb_waits(account):
    line = user("x" * 100_000)
    path = account.write("projects/p/a.jsonl", user("One") + line[:90_000])
    assert prompt(account.start(), "a") == "One"
    with path.open("a") as file:
        file.write(line[90_000:])
    assert prompt(account.start(), "a").startswith("xxx")


def test_r3_one_raised_version_reads_only_that_fact_again(account, lines_read):
    account.write("projects/p/a.jsonl", user("One") + user("Two"))
    account.start()
    raised = tuple(
        replace(fact, version=2, give=lambda note: "new") if fact.name == "title" else fact
        for fact in CLAUDE.facts
    )
    newer = replace(CLAUDE, facts=raised)
    lines_read.clear()
    assert account.start(newer).conversation("a").facts.title == "new"
    assert lines_read == [({"title"}, 1), ({"title"}, 2)]
    lines_read.clear()
    account.start(CLAUDE)  # the older deck still has its own rows
    account.start(newer)
    assert lines_read == []


def raised(program, name: str):
    """The program of a newer deck, in which this one fact has changed."""
    facts = tuple(
        replace(fact, version=fact.version + 1) if fact.name == name else fact
        for fact in program.facts
    )
    return replace(program, facts=facts)


EVERY_FACT = [(program, fact.name) for program in (CLAUDE, CODEX) for fact in program.facts]


def written_for(account: Account, program) -> tuple[Path, str]:
    """A conversation of two prompts, and its id."""
    if program is CLAUDE:
        return account.write("projects/p/a.jsonl", user("One") + user("Two")), "a"
    id = f"{'x':0>36}"
    return account.write(codex_path("x"), codex(id, "One", "Two")), id


@pytest.mark.parametrize(("program", "name"), EVERY_FACT, ids=lambda one: getattr(one, "name", one))
def test_r3_whichever_version_is_raised_only_that_fact_is_read_again(
    account, lines_read, program, name
):
    _, id = written_for(account, program)
    before = account.start(program).conversation(id)
    lines_read.clear()
    assert account.start(raised(program, name)).conversation(id) == before
    assert {one for facts, _ in lines_read for one in facts} == {name}


@pytest.mark.parametrize("program", [CLAUDE, CODEX], ids=["claude", "codex"])
def test_r3_a_raised_opening_and_a_file_that_is_not_recent_any_more(account, program):
    path, id = written_for(account, program)
    before = account.start(program).conversation(id).opening
    os.utime(path, (OLD, OLD))
    newer = raised(program, "opening")
    for _ in range(2):
        found = account.start(newer, newest=0).conversation(id)
        assert (found.opening, found.facts) == (before, None)


@pytest.mark.parametrize(
    "now",
    [user("Uno"), user("One") + user("Dos"), user("One") + user("Dos") + user("Tres")],
    ids=["shorter", "end rewritten", "end rewritten and longer"],
)
def test_r4_a_file_that_is_not_the_one_read_is_read_from_its_start(account, now):
    account.write("projects/p/a.jsonl", user("One") + user("Two"))
    account.start()
    account.write_again("projects/p/a.jsonl", now)
    whole = Reading(CLAUDE, account.folder, account.keep.with_name("other"))
    whole.look()
    again = account.start()
    assert again.conversation("a") == whole.conversation("a")


def test_r4_a_replaced_file_with_the_same_end_is_read_from_its_start(account):
    tail = "".join(user("y" * 500) for _ in range(12))
    path = account.write("projects/p/a.jsonl", user("One") + tail)
    account.start()
    new = account.write("projects/p/new", user("Uno") + tail + user("Two"))
    new.replace(path)
    assert account.start().conversation("a").facts.first_prompt == "Uno"


def test_r4_a_line_written_while_the_file_is_read_waits_for_the_next_look(
    account, monkeypatch, lines_read
):
    path = account.write("projects/p/a.jsonl", user("One") + user("Two"))
    real = on_module._Wanted.read

    def read(self, raw, place, number, helper, hidden):
        real(self, raw, place, number, helper, hidden)
        if number == 1:
            with path.open("a") as file:
                file.write(user("Three"))

    with monkeypatch.context() as patch:
        patch.setattr(on_module._Wanted, "read", read)
        assert prompt(account.start(), "a") == "Two"
    lines_read.clear()
    assert prompt(account.start(), "a") == "Three"
    assert [number for _, number in lines_read] == [3]
    path.write_text(user("New"))
    assert prompt(account.start(), "a") == "New"


def codex_path(id: str) -> str:
    return f"sessions/2026/11/29/rollout-2026-11-29T10-00-00-{id:0>36}.jsonl"


def test_r8_an_old_codex_file_gives_its_opening_until_opened(account, lines_read):
    id = f"{'x':0>36}"
    path = account.write(codex_path("x"), codex(id, "One", "Two"), old=True)
    reading = account.start(CODEX, newest=0)
    assert [number for _, number in lines_read] == [1]
    found = reading.conversation(id)
    assert (found.opening.folder, found.facts) == ("/work", None)
    assert reading.open(id).facts.talk.prompt == "Two"
    account.start(CODEX, newest=0)
    again = account.start(CODEX, newest=0).conversation(id)  # put away again at a start
    assert (again.opening.folder, again.facts) == ("/work", None)
    with path.open("a") as file:
        file.write(codex(id, "Three"))
    assert prompt(account.start(CODEX, newest=0), id) == "Three"


def test_r8_which_old_ones_are_read_whole(account):
    helper = {"subagent": {"thread_spawn": {"parent_thread_id": "p"}}}
    for number, source in enumerate(("cli", "cli", helper, "cli")):
        path = account.write(codex_path(str(number)), codex("s", "Hi", source=source))
        os.utime(path, (OLD + number, OLD + number))
    ids = [f"{number:0>36}" for number in range(4)]
    reading = Reading(CODEX, account.folder, account.keep, newest=1)
    reading.want([ids[0]])
    reading.look()
    whole = [bool(reading.conversation(id).facts) for id in ids]
    assert whole == [True, False, False, True]  # wanted, no, a helper, the newest chat


def test_no_such_conversation_is_not_an_error(account):
    assert account.start().open("a") is None
    empty = Reading(CLAUDE, account.folder / "new", account.keep)
    (account.folder / "new").mkdir()
    empty.look()
    assert (empty.conversations(), empty.faults) == ({}, ())  # an account without any yet


@needs_refusal
@pytest.mark.parametrize("what", ["", "projects", "projects/p"])
def test_r9_what_cannot_be_read_stays_as_last_known(account, what):
    account.write("projects/p/a.jsonl", user("One"))
    account.write("projects/q/b.jsonl", user("Two"))
    account.start()
    (account.folder / what).chmod(0)
    for reading in (account.start(), account.start()):  # over a restart as well
        a, b = reading.conversation("a"), reading.conversation("b")
        assert (a.confirmed, a.gone, a.facts.talk.prompt) == (False, False, "One")
        assert b.confirmed is (what == "projects/p")
        assert [fault.where for fault in reading.faults] == ["p" if "/" in what else ""]
        assert reading.why("a") == reading.faults[0]
        assert (reading.why("b") is None) is b.confirmed
        with pytest.raises(CouldNotRead):
            reading.open("never heard of")
    (account.folder / what).chmod(0o700)
    assert reading.look() >= {"a"}
    assert reading.conversation("a").confirmed
    assert reading.faults == ()


def test_r9_an_account_folder_that_is_missing_takes_nothing_away(account):
    account.write("projects/p/a.jsonl", user("One"))
    account.start()
    away = account.folder.rename(account.folder.with_name("away"))
    reading = account.start()
    assert (reading.conversation("a").confirmed, reading.conversation("a").gone) == (False, False)
    away.rename(account.folder)
    reading.look()
    assert reading.conversation("a").confirmed


@needs_refusal
def test_r9_a_refused_account_never_read_before_is_a_fault(account):
    account.folder.chmod(0)
    reading = account.start()
    assert [fault.where for fault in reading.faults] == [""]


@needs_refusal
def test_r9_one_file_that_is_refused(account):
    path = account.write("projects/p/a.jsonl", user("One"))
    account.write("projects/p/b.jsonl", user("Two"))
    reading = account.start()
    with path.open("a") as file:
        file.write(user("Three"))
    path.chmod(0)
    for _ in range(2):
        reading.look()
        found = reading.conversation("a")
        assert (found.confirmed, found.facts.talk.prompt) == (False, "One")
        assert reading.conversation("b").confirmed
        assert [fault.where for fault in reading.faults] == ["p/a.jsonl"]
        assert reading.open("never heard of") is None  # that file is another chat's
    path.chmod(0o600)
    reading.look()
    assert (prompt(reading, "a"), reading.conversation("a").confirmed) == ("Three", True)
    assert reading.faults == ()


def test_r10_a_deleted_file_keeps_its_facts_until_let_go(account):
    path = account.write("projects/p/a.jsonl", user("One"))
    account.start()
    path.unlink()
    for reading in (account.start(), account.start()):
        found = reading.conversation("a")
        assert (found.gone, found.confirmed, found.facts.talk.prompt) == (True, True, "One")
        assert reading.open("a") == found
    reading.let_go("a")
    assert reading.conversation("a") is None
    assert account.start().conversation("a") is None


@needs_refusal
def test_r10_letting_go_while_nothing_can_be_saved(account, tmp_path):
    path = account.write("projects/p/a.jsonl", user("One"))
    account.keep = tmp_path / "shut" / "deck.reading"
    account.keep.parent.mkdir(0o500)
    reading = account.start()
    path.unlink()
    reading.look()
    reading.let_go("a")
    account.write("projects/p/b.jsonl", user("Two"))
    assert reading.look() == {"b"}


def test_r10_a_file_that_came_back_is_not_let_go(account):
    path = account.write("projects/p/a.jsonl", user("One"))
    reading = account.start()
    path.unlink()
    reading.look()
    account.write_again("projects/p/a.jsonl", user("Uno"))
    reading.look()
    reading.let_go("a")
    assert (prompt(reading, "a"), reading.conversation("a").gone) == ("Uno", False)


def test_r10_a_chat_that_moved_to_another_folder_is_one_chat(account):
    account.write("projects/p/a.jsonl", user("One"))
    reading = account.start()
    (account.projects / "q").mkdir()
    (account.projects / "p/a.jsonl").rename(account.projects / "q/a.jsonl")
    for each in (reading, account.start()):
        each.look()
        found = each.conversation("a")
        assert (found.path.parent.name, found.gone, found.confirmed) == ("q", False, True)
    (account.projects / "q/a.jsonl").unlink()  # the earlier place does not come back
    assert account.start().conversation("a").path.parent.name == "q"


def test_r10_of_two_copies_the_one_written_last_counts(account):
    account.write("projects/p/a.jsonl", user("One"), old=True)
    account.write("projects/q/a.jsonl", user("Two"))
    assert prompt(account.start(), "a") == "Two"
    shutil.rmtree(account.projects / "q")
    assert prompt(account.start(), "a") == "One"


def spoilt_note(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE rows SET note = '{'")
    conn.close()


def another_form(path: Path) -> None:
    with sqlite3.connect(path) as conn:
        conn.executescript("DROP TABLE rows; CREATE TABLE rows (x); PRAGMA user_version = 99")
    conn.close()


@pytest.mark.parametrize(
    "spoil",
    [
        lambda path: path.write_bytes(b"not a database" * 500),
        lambda path: path.unlink(),
        spoilt_note,
        another_form,
    ],
    ids=["damaged", "deleted", "spoilt note", "another form"],
)
def test_r11_a_spoilt_disposable_file_costs_only_reading(account, spoil, lines_read):
    account.write("projects/p/a.jsonl", user("One"))
    account.start()
    for ending in ("-wal", "-shm"):
        account.keep.with_name(account.keep.name + ending).unlink(missing_ok=True)
    spoil(account.keep)
    assert prompt(account.start(), "a") == "One"
    lines_read.clear()
    account.start()
    assert lines_read == []  # and it is whole again


def test_r11_a_locked_disposable_file_is_done_without(account, monkeypatch):
    monkeypatch.setattr("agentdeck.reading.keep._LOCK_WAIT_S", 0.01)
    account.write("projects/p/a.jsonl", user("One"))
    account.start()
    conn = sqlite3.connect(account.keep, isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    reading = account.start()
    assert prompt(reading, "a") == "One"
    conn.close()
    reading.save()  # what could not be saved then is saved now
    assert prompt(account.start(), "a") == "One"


@needs_refusal
def test_r11_a_refused_folder_for_the_disposable_file(account, tmp_path):
    account.write("projects/p/a.jsonl", user("One"))
    account.keep = tmp_path / "shut" / "deck.reading"
    account.keep.parent.mkdir(0o500)
    assert prompt(account.start(), "a") == "One"


def test_the_disposable_file_is_the_owners_only_and_named_after_the_database(tmp_path, account):
    account.write("projects/p/a.jsonl", user("One"))
    account.start()
    assert account.keep.stat().st_mode & 0o777 == 0o600
    assert keep_path(tmp_path / "deck.db", "a/b") == tmp_path / "deck.db.a-b.reading"


def test_r12_hiding_lines_and_showing_them_again(account):
    account.write("projects/p/a.jsonl", user("One") + user("Two"))
    reading = account.start()
    assert reading.hide("a", ((2, 2),)).facts.talk.prompt == "One"
    reading.save()
    assert prompt(account.start(hidden={"a": [[2, 2]]}), "a") == "One"
    assert prompt(account.start(), "a") == "Two"  # though the file has not changed
    reading = account.start(hidden={"a": ((2, 2),)})
    assert reading.hide("a", ()).facts.talk.prompt == "Two"


def followed(account: Account, *steps, program=CLAUDE) -> list[frozenset[str]]:
    """What ``follow`` tells at first and after each step, each within some seconds."""

    async def run() -> list[frozenset[str]]:
        reading = Reading(program, account.folder, account.keep)
        following = reading.follow()
        told = [await asyncio.wait_for(anext(following), 10)]
        for step in steps:
            step()
            while not (moved := await asyncio.wait_for(anext(following), 10)):
                pass
            told.append(moved)
        await following.aclose()
        return told

    return asyncio.run(run())


def test_r13_following_new_lines_files_folders_and_deletions(account):
    path = account.write("projects/p/a.jsonl", user("One"))

    def add() -> None:
        with path.open("a") as file:
            file.write(user("Two"))

    told = followed(
        account,
        add,
        lambda: account.write("projects/q/b.jsonl", user("New")),
        lambda: path.unlink(),
    )
    assert told == [{"a"}, {"a"}, {"b"}, {"a"}]
    reading = account.start()  # saved at the end
    assert (prompt(reading, "a"), reading.conversation("a").gone) == ("Two", True)


def test_r13_a_new_line_reads_only_its_own_file(account, monkeypatch):
    path = account.write("projects/p/a.jsonl", user("One"))
    looks = []
    real = Reading.look
    monkeypatch.setattr(Reading, "look", lambda self: looks.append(1) or real(self))

    def add(text: str) -> None:
        with path.open("a") as file:
            file.write(user(text))
        (path.parent / "notes.txt").write_text(text)  # no conversation

    assert followed(account, lambda: add("Two"), lambda: add("Three"))[1:] == [{"a"}, {"a"}]
    assert len(looks) == 1


def test_r13_an_account_whose_first_conversation_comes_later(account):
    account.projects.rmdir()
    told = followed(account, lambda: account.write("projects/p/a.jsonl", user("One")))
    assert told[1] == {"a"}


def test_r13_a_conversations_folder_made_anew_is_heard_too(account):
    account.write("projects/p/a.jsonl", user("One"))

    def again() -> None:
        shutil.rmtree(account.projects)
        account.write("projects/p/b.jsonl", user("Two"))

    def add() -> None:
        with (account.projects / "p/b.jsonl").open("a") as file:
            file.write(user("Three"))

    assert followed(account, again, add)[1:] == [{"a", "b"}, {"b"}]


def test_r13_a_change_nobody_announced_is_found_at_the_next_look(account, monkeypatch):
    monkeypatch.setattr(account_module, "LOOK_EVERY_S", 0.05)
    monkeypatch.setattr(Reading, "_listen", lambda self: None)
    told = followed(account, lambda: account.write("projects/p/a.jsonl", user("One")))
    assert told == [frozenset(), {"a"}]


def test_reading_decides_no_states_and_knows_no_records():
    """It gives facts to State and Chats, so it imports neither them nor today's records."""
    allowed = {"deck_notices", "note_text", "providers.session_guide_markers", "sqlite_open"}
    outside = set()
    for path in Path(agentdeck.reading.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.level == 2:
                outside.add(node.module)
            elif isinstance(node, ast.ImportFrom) and not node.level:
                assert not node.module.startswith("agentdeck")
    assert outside == allowed


async def test_an_account_never_read_before_is_read_by_a_program_of_its_own(account, monkeypatch):
    account.write("projects/p/a.jsonl", user("hello"))
    account.write("projects/p/b.jsonl", user("old"), old=True)
    asked, ended = [], []

    async def start(program, *command):
        asked.append(command)
        monkeypatch.setattr(sys, "argv", list(command[1:]))
        before = signal.getsignal(signal.SIGTERM)
        runpy.run_module(command[1], run_name="__main__")
        signal.signal(signal.SIGTERM, before)

        async def wait():
            ended.append(True)
            return 0

        return SimpleNamespace(wait=wait, returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    reading = Reading(CLAUDE, account.folder, account.keep, newest=1)
    await reading.read_apart()
    assert len(asked) == len(ended) == 1

    def refuse(*_, **__):
        raise AssertionError("a file was read again")

    monkeypatch.setattr(account_module, "read_on", refuse)
    assert reading.look() == {"a", "b"}
    assert reading.conversation("a").facts is not None and reading.conversation("b").facts is None

    await Reading(CLAUDE, account.folder, account.keep).read_apart()
    assert len(asked) == 1, "only the first time"


async def test_the_program_that_reads_apart_ends_with_who_asked(account, monkeypatch):
    begun, ended = asyncio.Event(), asyncio.Event()

    async def wait():
        begun.set()
        await ended.wait()

    async def start(*_):
        return SimpleNamespace(wait=wait, returncode=None, terminate=ended.set)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    reading = asyncio.create_task(Reading(CLAUDE, account.folder, account.keep).read_apart())
    await begun.wait()
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    assert reading.cancelled() and ended.is_set()
