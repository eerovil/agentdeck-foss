"""The recent chats in memory and the marks of pages (#6719); names follow Acceptance v3 there."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from agentdeck import chat_table as module
from agentdeck.app import create_app
from agentdeck.chat_state import Why, Word
from agentdeck.chat_table import ChatTable
from agentdeck.chats import By, Chats, Kind, Question, Seen
from agentdeck.config import AppConfig
from agentdeck.db import Db
from agentdeck.reading import CLAUDE, Reading, keep_path
from agentdeck.saving import NotRead

ACCOUNT = "claude_code:main"
A, B, C, D, E = (f"{ACCOUNT}:{name}" for name in "abcde")


class Deck:
    """One account's files, the records, and a second program that saves."""

    def __init__(self, folder) -> None:
        self.projects = folder / "account" / "projects" / "work"
        self.projects.mkdir(parents=True)
        Db(folder / "deck.db").close()
        self.database = folder / "deck.db"
        self.other = Chats(self.database)
        self.table = self.start()

    def start(self) -> ChatTable:
        keep = keep_path(self.database, ACCOUNT)
        self.reading = Reading(CLAUDE, self.projects.parents[1], keep, newest=0)
        return ChatTable(self.database, {ACCOUNT: self.reading})

    def write(self, session: str, *said: dict, ago: float = 0, inside: str = "") -> str:
        at = (datetime.now(UTC) - timedelta(minutes=ago)).isoformat()
        name = session.rpartition(":")[2]
        path = self.projects / f"{name}.jsonl"
        if inside:
            path = self.projects / inside.rpartition(":")[2] / "subagents" / f"agent-{name}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as file:
            for one in said:
                file.write(json.dumps({"timestamp": at, "cwd": "/work", **one}) + "\n")
        os.utime(path, (time.time() - ago * 60,) * 2)
        return session

    def chat(self, session: str, *said: dict, ago: float = 1) -> str:
        """A chat that the deck started, at rest unless told otherwise."""
        self.write(session, *(said or (user("hi"), DONE)), ago=ago)
        id = self.other.saw([Seen(session, ACCOUNT, "", "/work", "interactive")])[session]
        self.other.tie(f"secret-{session}", session)
        return id

    def look(self) -> None:
        """What ``follow`` does after a change."""
        self.table._take({f"{ACCOUNT}:{id}" for id in self.reading.look()})

    def marks(self, *ids: str) -> dict[str, str]:
        ones = {id: one.mark for id in ids if (one := self.table.one(id))}
        return {"list": self.table.listing().mark, **ones}

    def moved(self, before: dict[str, str]) -> set[str]:
        self.look()
        after = self.marks(*before.keys() - {"list"})
        return {page for page in before if before[page] != after.get(page)}

    def listed(self) -> list[str]:
        return [row.chat.id for row in self.table.listing().rows]


def user(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def says(text: str, stop: str | None = "end_turn") -> dict:
    content = [{"type": "text", "text": text}]
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": content, "stop_reason": stop},
    }


DONE = says("done")


@pytest.fixture
def deck(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "NEWEST", 0)
    made = Deck(tmp_path)
    yield made
    made.table.close()
    made.other.close()


def test_t1_each_saved_change_moves_the_pages_that_show_it(deck):
    a, b, c = deck.chat(A), deck.chat(B, ago=2), deck.chat(C, ago=3)
    deck.look()
    assert deck.listed() == [a, b, c]
    assert [row.chat.id for row in deck.table.listing(2).rows] == [a, b]
    assert deck.table.listing(2).total == 3
    at = datetime.now(UTC)
    question = Question(A, "Which?", "tool", at, 9, 9, A, None, None)
    changes = {
        "title": lambda: deck.other.name(A, "New name", By.PERSON),
        "no title": lambda: deck.other.clear_name(A, By.PERSON),
        "pull request": lambda: deck.other.add_links(A, pull_requests=[("o/r", 1, "")]),
        "issue": lambda: deck.other.add_links(A, issues=[("o/r", 2)]),
        "report": lambda: deck.other.report(A, "waiting", "Look"),
        "no report": lambda: deck.other.clear_report(A),
        "question": lambda: deck.other.ask(question),
        "opened": lambda: deck.other.opened(A),
        "hidden lines": lambda: deck.other.hide_lines(A, 1, 1),
        "side chat": lambda: deck.other.claim(Kind.SIDE, "side", A, line=1, request="r"),
    }
    for name, change in changes.items():
        before, states = deck.marks(a, b, c), deck.table.state_numbers()
        change()
        assert deck.moved(before) == {"list", a}, name
        # Pages that take only the state from here are not drawn again for the rest (#6885).
        now = deck.table.state_numbers()
        assert {id for id in now if now[id] != states[id]} <= (
            {a} if name in ("report", "no report", "question") else set()
        ), name
        assert deck.moved(deck.marks(a, b, c)) == set(), name


def test_t1_families_next_sessions_and_joined_chats(deck):
    a, b, c = deck.chat(A), deck.chat(B, ago=2), deck.chat(C, ago=3)
    deck.look()
    before = deck.marks(a, b, c)
    deck.other.helper(B, A)
    assert deck.moved(before) == {"list", a, b}
    assert deck.listed() == [a, c]
    assert [row.chat.id for row in deck.table.one(a).helpers] == [b]
    assert deck.table.one(b).parent.chat.id == a

    before = deck.marks(a, b, c)
    deck.other.helper(B, C)  # the parent it had is told too
    assert deck.moved(before) == {"list", a, b, c}
    assert deck.table.one(a).helpers == () and deck.table.one(b).parent.chat.id == c

    before = deck.marks(a, b, c)
    deck.other.claim(Kind.NEXT, "next", A)
    deck.write(D, user("on"), DONE)
    d = deck.other.saw([Seen(D, ACCOUNT, "", "/work", "interactive")])[D]
    deck.look()
    assert deck.table.one(d).row.chat.id == d
    assert deck.other.tie("next", D) == a
    assert deck.moved(before) == {"list", a}
    assert deck.table.one(d).row.chat.id == a  # its first id is an address now
    assert [s.key for s in deck.table.one(a).row.chat.sessions] == [A, D]


def test_t2_a_new_line_moves_its_chat_and_the_parent_of_a_helper(deck):
    a, b, c = deck.chat(A), deck.chat(B, ago=2), deck.chat(C, ago=3)
    deck.other.helper(C, B)
    deck.look()
    before = deck.marks(a, b, c)
    deck.write(C, user("go on"))
    assert deck.moved(before) == {"list", b, c}
    parent, helper = deck.table.one(b).row, deck.table.one(c).row
    assert (helper.state.word, helper.state.why) == (Word.WORKING, Why.TURN)
    assert (parent.state.word, parent.state.why) == (Word.WORKING, Why.OTHERS)
    assert not parent.state.turn_open

    before = deck.marks(a, b, c)
    deck.write(C, DONE)
    assert deck.moved(before) == {"list", b, c}
    assert deck.table.one(b).row.state.word is Word.RESTING


def test_t2_a_helper_that_is_no_chat_of_its_own_works_for_its_parent(deck):
    a = deck.chat(A)
    deck.look()
    line = {"isSidechain": True, "sessionId": "a"}
    deck.write("h", {**user("look"), **line}, inside=A)
    deck.look()
    assert deck.table.one(a).row.state.why is Why.OTHERS
    assert deck.listed() == [a]
    deck.write("h", {**DONE, **line}, inside=A)
    deck.look()
    assert deck.table.one(a).row.state.word is Word.RESTING


def test_t2_a_loop_of_parents_ends(deck):
    a, b = deck.chat(A), deck.chat(B)
    deck.other.helper(A, B)
    deck.other.helper(B, A)
    deck.look()
    for lines, word in ((user("go"), Word.WORKING), (DONE, Word.RESTING)):
        deck.write(A, lines)
        deck.look()
        assert deck.table.one(a).row.state.word is word
    assert deck.table.one(b).row.state.word is Word.RESTING


def test_t3_a_state_ends_by_itself_and_nothing_is_done_before(deck, monkeypatch):
    # Quiet for nearly 10 minutes in the middle of a turn: 0.2 s are left.
    a = deck.chat(A, user("go"), ago=10 - 0.2 / 60)

    async def run():
        takes = []
        take = deck.table._take
        monkeypatch.setattr(deck.table, "_take", lambda *a, **k: (takes.append(a), take(*a, **k)))
        async with following(deck.table):
            turned, count = deck.table.turned, len(takes)
            if deck.table.one(a).row.state.word is Word.WORKING:  # a slow computer missed it
                await asyncio.wait_for(turned.wait(), 5)
                assert len(takes) == count + 1
            assert deck.table.one(a).row.state.why is Why.WENT_QUIET

    asyncio.run(run())


def moved_on(deck, *said: dict, ago: float) -> str:
    """A chat that went from session A to B, where it rests."""
    chat = deck.chat(A, *said, ago=ago)
    deck.other.claim(Kind.NEXT, "next", A)
    assert deck.other.tie("next", B) == chat
    deck.write(B, user("go on"), DONE, ago=1)
    deck.look()
    return chat


def of_earlier(deck, chat: str):
    row = deck.table.one(chat).row
    assert (row.state.word, row.state.session) == (Word.RESTING, B)
    return row.earlier.get(A)


ASKING = {
    "type": "assistant",
    "message": {
        "role": "assistant",
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "tool_use",
                "id": "q",
                "name": "AskUserQuestion",
                "input": {"questions": [{"question": "Which?", "options": []}]},
            }
        ],
    },
}


@pytest.mark.parametrize(
    ("said", "ago", "word", "why"),
    [
        ([user("go")], 9.98, Word.WORKING, Why.TURN),
        ([user("go")], 10, Word.RESTING, Why.WENT_QUIET),
        ([user("go")], 10.02, Word.RESTING, Why.WENT_QUIET),
        ([user("go"), DONE], 5, Word.RESTING, Why.FINISHED),
        ([user("go"), {**says("API Error: 500", "stop_sequence"), "isApiErrorMessage": True}], 5,
         Word.FAILED, Why.FAILURE),
        ([user("go"), ASKING], 5, Word.ASKS, Why.QUESTION),
    ],
)  # fmt: skip
def test_a2_an_earlier_session_says_what_its_own_file_says(deck, said, ago, word, why):
    earlier = of_earlier(deck, moved_on(deck, *said, ago=ago))
    assert (earlier.word, earlier.why, earlier.session) == (word, why, A)
    assert earlier.confirmed is (why is not Why.WENT_QUIET)


def test_a3_what_speaks_for_the_chat_says_nothing_of_an_earlier_session(deck):
    chat = moved_on(deck, user("go"), DONE, ago=5)
    deck.other.report(A, "waiting", "Look")
    asked = Question(A, "Which?", "tool", datetime.now(UTC), 9, 9, A, None, None)
    deck.other.ask(asked)
    deck.look()
    row = deck.table.one(chat).row
    assert (row.earlier[A].word, row.earlier[A].question) == (Word.RESTING, None)
    assert row.earlier.keys() == {A}


def test_a4_an_earlier_session_whose_file_is_gone_is_not_known_until_it_is_back(deck):
    chat = moved_on(deck, user("go"), DONE, ago=5)
    before = deck.marks(chat)
    path = deck.projects / "a.jsonl"
    path.rename(aside := deck.projects / "aside")
    assert chat in deck.moved(before) and of_earlier(deck, chat) is None
    before = deck.marks(chat)
    aside.rename(path)
    assert chat in deck.moved(before) and of_earlier(deck, chat).why is Why.FINISHED


def test_a5_pages_hear_of_an_earlier_session_though_the_chat_stays_as_it_is(deck, monkeypatch):
    chat = moved_on(deck, user("go"), ago=5)
    row = deck.table.one(chat).row
    assert row.state.until is None and row.until == row.earlier[A].until  # when it goes quiet
    before = deck.marks(chat)
    monkeypatch.setattr(module, "_is_due", lambda *_: True)
    assert chat not in deck.moved(before)  # worked out again, and nothing to see
    states = deck.table.state_numbers()
    deck.write(A, DONE)
    assert chat in deck.moved(before)
    assert deck.table.state_numbers()[chat] != states[chat]

    # A failed read of old chats is told too: what the pages have is then old.
    def fail(*_):
        raise NotRead("busy")

    monkeypatch.setattr(deck.table._chats, "moved_since", fail)
    turned = deck.table.turned
    old = deck.chat(C)
    with pytest.raises(NotRead):
        asyncio.run(deck.table.keep({C}))
    assert old and turned.is_set() and deck.table.old_since


def test_t4_a_failed_read_keeps_the_picture_and_loses_nothing(deck, monkeypatch):
    a, b = deck.chat(A), deck.chat(B, ago=2)
    deck.look()
    mark = deck.table.listing().mark
    deck.other.name(A, "New name", By.PERSON)
    deck.write(B, user("go on"))
    c = deck.chat(C)
    for step in ("moved_since", "ids_of", "chats"):  # wherever in the change it fails

        def fail(*_):
            raise NotRead("the disk")

        with monkeypatch.context() as patched, pytest.raises(NotRead):
            patched.setattr(deck.table._chats, step, fail)
            deck.look()
        seen = deck.table.listing()
        assert seen.old_since and seen.mark != mark
        assert (len(seen.rows), deck.table.one(a).row.title) == (2, "hi")
        with monkeypatch.context() as patched:
            patched.setattr(deck.table._chats, step, fail)
            opened = asyncio.run(deck.table.open(a))
            assert opened.old_since and opened.row.title == "hi"
            with pytest.raises(NotRead):  # not known, which is not "no such chat"
                asyncio.run(deck.table.open(c))
    deck.look()
    seen = deck.table.listing()
    assert seen.old_since is None and {row.chat.id for row in seen.rows} == {a, b, c}
    assert deck.table.one(a).row.title == "New name"
    assert deck.table.one(b).row.state.word is Word.WORKING


def test_t5_an_old_chat_opens_alone_and_leaves_again(deck):
    long_ago = 30 * 24 * 60
    old_at = datetime.now(UTC) - timedelta(days=30)
    a = deck.chat(A)
    deck.write(B, user("old words"), DONE, ago=long_ago)
    seen = [Seen(B, ACCOUNT, "", "/work", "interactive")]
    b = deck.other.saw(seen, at=old_at)[B]
    deck.other.tie("old", B)
    deck.look()
    assert deck.listed() == [a] and deck.table.one(b) is None

    async def open(id):
        return await deck.table.open(id)

    found = asyncio.run(open(b))
    assert (found.row.title, found.row.state.word) == ("old words", Word.RESTING)
    assert deck.listed() == [a, b]
    assert asyncio.run(open("no such chat")) is None

    deck.table._opened[b] -= module.USED
    deck.table._tidy_at = datetime.now(UTC)
    deck.look()
    assert deck.listed() == [a] and deck.table.one(b) is None


def test_the_deck_keeps_old_chats_at_hand_and_a_failure_stays_with_its_old_session(
    deck, monkeypatch
):
    monkeypatch.setattr(module, "AT_ONCE", 1)
    long_ago, old_at = 30 * 24 * 60, datetime.now(UTC) - timedelta(days=30)
    failed = {**says("API Error: 500", "stop_sequence"), "isApiErrorMessage": True}
    recent = deck.chat(D)
    ids = {}
    for key, *lines in ((A, user("one"), failed), (B, user("go on"), DONE), (C, user("two"), DONE)):
        deck.write(key, *lines, ago=long_ago)
        seen = [Seen(key, ACCOUNT, "", "/work", "interactive")]
        ids[key] = deck.other.saw(seen, at=old_at)[key]
    deck.other.claim(Kind.NEXT, "next", A)
    assert deck.other.tie("next", B) == ids[A]
    gone = deck.other.saw([Seen(E, ACCOUNT, "", "/work", "interactive")], at=old_at)[E]
    deck.table._tidy_at = None
    monkeypatch.setattr(module, "USED", timedelta(0))
    deck.look()
    assert deck.table.state_numbers().keys() == {recent}

    asyncio.run(deck.table.keep({A, B, C, D, E}))
    assert deck.table.state_numbers().keys() == {recent, ids[A], ids[C], gone}
    went_on = deck.table.one(ids[A]).row.state
    assert (went_on.word, went_on.session) == (Word.RESTING, B)
    assert deck.table.one(ids[C]).row.state.word is Word.RESTING
    assert deck.table.one(gone).row.state.word is Word.NOT_KNOWN  # its file is gone
    deck.table._tidy_at = None
    deck.look()
    assert len(deck.table.state_numbers()) == 4

    asyncio.run(deck.table.keep({D}))
    deck.table._tidy_at = None
    deck.look()
    assert deck.table.state_numbers().keys() == {recent}


def test_t6_a_file_shows_when_the_records_have_a_chat_for_it(deck):
    deck.write(A, user("hi"), DONE)
    deck.look()
    assert deck.listed() == []
    a = deck.other.saw([Seen(A, ACCOUNT, "", "/work", "interactive")])[A]
    deck.other.tie("late", A)
    deck.look()
    assert deck.listed() == [a]
    assert deck.table.one(a).row.state.why is Why.FINISHED


def test_t7_a_run_nobody_started_here_is_listed_only_while_it_goes_on(deck):
    deck.write(A, user("one question"))
    a = deck.other.saw([Seen(A, ACCOUNT, "", "/work", None)])[A]
    deck.look()
    assert deck.listed() == [a]
    deck.write(A, DONE)
    deck.look()
    assert deck.listed() == [] and deck.table.one(a) is not None


def test_t8_another_start_gives_the_same_and_every_page_draws_once(deck):
    a, b = deck.chat(A), deck.chat(B, ago=2)
    deck.other.helper(B, A)
    deck.look()
    before, rows = deck.marks(a, b), [deck.table.one(id).row.shown() for id in (a, b)]
    deck.reading.save()
    deck.table.close()
    deck.table = deck.start()
    assert deck.moved(before) == {"list", a, b}
    assert [deck.table.one(id).row.shown() for id in (a, b)] == rows


@asynccontextmanager
async def following(table: ChatTable):
    task = asyncio.create_task(table.follow())
    try:
        await asyncio.wait_for(table.ready.wait(), 5)
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_another_programs_save_reaches_an_open_page_through_the_bell(deck):
    a = deck.chat(A)

    async def run():
        async with following(deck.table):
            turned, mark = deck.table.turned, deck.table.one(a).mark
            await asyncio.to_thread(deck.other.name, A, "New name", By.PERSON)
            await asyncio.wait_for(turned.wait(), 2)
            assert deck.table.one(a).mark != mark
            assert deck.table.one(a).row.title == "New name"

    asyncio.run(run())


def test_t9_the_pages_are_only_on_a_trial_copy(deck):
    a, b = deck.chat(A), deck.chat(B, user("go"))
    deck.other.helper(B, A)
    deck.other.name(A, "<b>First</b>", By.AGENT)
    assert not AppConfig().server.trial_chats

    history = {"db_path": str(deck.database)}
    trial = create_app(AppConfig(server={"trial_chats": True}, history=history))
    trial.state.chat_door.table = deck.table
    pages = TestClient(trial)
    assert "Reading the agents" in pages.get("/trial/chats").text
    deck.look()
    deck.table.ready.set()
    shown = pages.get("/trial/chats").text
    assert "1 chats" in shown and "&lt;b&gt;First&lt;/b&gt;" in shown and "1 helper" in shown
    one = pages.get(f"/trial/chats/{a}").text
    assert f'href="/trial/chats/{b}"' in one and "others work for it" in one
    assert pages.get("/trial/chats/none").status_code == 404

    old = deck.table.one(a).mark
    assert pages.post(f"/trial/chats/{a}/title", data={"title": "Second"}).status_code == 204
    deck.look()
    moved = pages.get("/trial/chats/marks", params={"mark": old, "chat": a})
    assert "event: moved" in moved.text
    assert "Second" in pages.get(f"/trial/chats/{a}").text
