"""What the new core's records say of a chat, in the table of the chats (#6721).

The rows are made by the core's own code, so that their shape is the one it really writes."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_chat_table import ACCOUNT, DONE, A, B, Deck, following, user

from agentdeck.chat_door import _new_table, drawn
from agentdeck.chat_state import Why, Word
from agentdeck.chat_table import ChatTable
from agentdeck.chats import Kind
from agentdeck.core import moves, records
from agentdeck.core_says import CoreRecords
from agentdeck.models import InteractionQuestion, PendingInteraction, Session, SessionStatus
from agentdeck.saving import ANY_NUMBER, NotRead, Saver, Statement, Step
from agentdeck.work_overview import _leg_unclear

ASKED_AT = 1_800_000_000.0


class CoreDeck(Deck):
    """The new core's tables beside the deck's, and its runner as the one that writes them."""

    def __init__(self, folder) -> None:
        super().__init__(folder)
        self.runner = Saver(self.database, records.FORMS)
        self.alive()

    def save(self, sql: str, *values) -> None:
        self.runner.save(Step((Statement(sql, values, ANY_NUMBER),)))

    def alive(self, ago: float = 0) -> None:
        self.save(
            "INSERT INTO core_joined (account, alive_at) VALUES (?1, ?2)"
            " ON CONFLICT (account) DO UPDATE SET alive_at = ?2",
            ACCOUNT, time.time() - ago,
        )  # fmt: skip

    def runs(self, chat: str, session: str, seen_ago: float = 0, **row) -> None:
        """The runner saves how the chat's program is."""
        self.save(
            "INSERT OR IGNORE INTO core_chats (id, account, worker_key) VALUES (?, ?, ?)",
            chat, ACCOUNT, f"w-{chat}",
        )  # fmt: skip
        view = {
            "session_id": session.rpartition(":")[2], "live": True, "turn_active": False,
            "effective_activity": False, "background_agent_count": 0, "turn_open_at": 0.0,
            "last_result_at": 0.0, "last_result_subtype": "", "pending_interaction": None,
            "open_questions": None, "model": None, "effort": None, "permission_mode": None,
        } | row  # fmt: skip
        words = json.dumps(view, sort_keys=True)
        seen = time.time() - seen_ago
        change = moves.chat_change(
            chat, ACCOUNT, f"w-{chat}", view, words, seen, False, "this start"
        )
        self.runner.save(Step((change,)))

    def with_core(self) -> None:
        self.table.close()
        self.table = ChatTable(self.database, {ACCOUNT: self.reading}, CoreRecords(self.database))
        self.look()

    def state(self, chat: str):
        return self.table.one(chat).row.state


@pytest.fixture
def deck(tmp_path):
    deck = CoreDeck(tmp_path)
    yield deck
    deck.table.close()
    deck.other.close()
    deck.runner.close()


def turn(ago: float) -> dict:
    at = time.time() - ago
    return {"turn_active": True, "effective_activity": True, "turn_open_at": at}


def config(deck):
    return SimpleNamespace(history=SimpleNamespace(db_path=str(deck.database)), accounts=[])


def test_without_the_new_core_its_records_change_no_answer(deck):
    """Also those it left behind when the choice went back to today's."""
    quiet = deck.chat(A, user("go"), ago=11)
    works = deck.chat(B, user("go"), ago=2)
    deck.look()
    before = deck.state(quiet), deck.state(works)
    assert [(one.word, one.why, one.confirmed) for one in before] == [
        (Word.RESTING, Why.WENT_QUIET, False),
        (Word.WORKING, Why.TURN, True),
    ]
    marks = deck.marks(quiet, works)
    deck.runs(quiet, A, **turn(660))
    deck.runs(works, B)
    assert deck.moved(marks) == set()
    assert (deck.state(quiet), deck.state(works)) == before

    for mode, asked in ((None, False), (records.OLD, False), (records.NEW, True)):
        if mode:
            deck.runner.save(records.choose_mode(mode))
        table = _new_table(config(deck))
        assert (table._core is not None) is asked
        table.close()


def test_a_silent_tool_goes_on_for_as_long_as_the_core_says_so(deck):
    a = deck.chat(A, user("go"), ago=30)
    deck.runs(a, A, seen_ago=1800, **turn(1800))
    deck.with_core()
    state = deck.state(a)
    assert (state.word, state.why, state.confirmed) == (Word.WORKING, Why.TURN, True)
    assert state.turn_sure and state.session == A
    left = state.until - datetime.now(UTC)
    assert timedelta(seconds=170) < left <= timedelta(seconds=records.ALIVE_FOR_S)

    marks = deck.marks(a)
    deck.runs(a, A)  # it ended, before the file tells how
    assert deck.moved(marks) == {"list", a}
    assert (deck.state(a).word, deck.state(a).confirmed) == (Word.RESTING, True)


def test_the_cores_word_ends_with_its_runner(deck):
    a, b = deck.chat(A, user("go"), ago=30), deck.chat(B, user("go"), ago=2)
    for chat, session, ago in ((a, A, 1800), (b, B, 120)):
        deck.runs(chat, session, seen_ago=ago, **turn(ago))
    deck.with_core()
    assert deck.state(a).word is deck.state(b).word is Word.WORKING

    def due():
        rows = deck.table._picture.rows
        for id, row in rows.items():
            rows[id] = replace(row, state=replace(row.state, until=datetime.now(UTC)))

    deck.alive(ago=records.ALIVE_FOR_S - 20)
    due()
    deck.look()
    assert deck.state(a).confirmed and deck.state(b).confirmed

    deck.alive(ago=records.ALIVE_FOR_S + 1)  # nothing announces this
    due()
    deck.look()
    silent, recent = deck.state(a), deck.state(b)
    assert (silent.word, silent.why, silent.confirmed) == (Word.NOT_KNOWN, Why.NO_CORE, False)
    # The last answer stands for at most 10 minutes after the last sign of life.
    assert (recent.word, recent.confirmed, recent.turn_sure) == (Word.WORKING, False, False)
    assert silent.until <= datetime.now(UTC) + timedelta(minutes=1)
    # Its Work stays listed (#6869): one that rested when last seen is no reason for that.
    rested = replace(silent, word=Word.RESTING, why=Why.FINISHED)
    for state, unclear in ((silent, True), (recent, False), (rested, False)):
        found = Session(A, ACCOUNT, "a", SessionStatus.IDLE, last_activity=datetime.now(UTC))
        page = drawn(found, state)
        assert _leg_unclear(page) is unclear
        assert page.state_unknown is (state is not recent)

    deck.alive()  # the same runner goes on, and nothing announces that either
    due()
    deck.look()
    assert deck.state(a).word is Word.WORKING and deck.state(a).confirmed

    deck.save("DELETE FROM core_joined")  # it stops in good order, which is told
    deck.look()
    assert not deck.state(a).confirmed
    deck.alive()
    deck.look()
    assert deck.state(a).confirmed


def box(**more) -> dict:
    asked = {"id": "q1", "kind": "ask", "thread_id": "a", "turn_id": None, "title": "Asks"}
    return asdict(PendingInteraction(**asked, asked_at=ASKED_AT, **more))


@pytest.mark.parametrize("held", [True, False], ids=["holds the turn", "goes on without"])
def test_a_question_that_the_core_has_is_shown(deck, held):
    a = deck.chat(A)
    asked = box(questions=(InteractionQuestion("1", "Colour", "Which colour?"),))
    names = ("pending_interaction", "open_questions")
    deck.runs(a, A, **{names[0 if held else 1]: asked}, **turn(60))
    deck.with_core()
    state = deck.state(a)
    assert state.question == "Which colour?"
    assert state.word is (Word.ASKS if held else Word.WORKING)
    deck.runs(a, A, **{names[0 if held else 1]: asked})
    deck.look()
    state = deck.state(a)
    assert (state.word, state.since) == (Word.ASKS, datetime.fromtimestamp(ASKED_AT, UTC))


def test_a_permission_the_agent_waits_for_is_a_question(deck):
    a = deck.chat(A)
    deck.runs(a, A, pending_interaction=box(message="Run rm?"), **turn(5))
    deck.with_core()
    assert (deck.state(a).word, deck.state(a).question) == (Word.ASKS, "Run rm?")


def test_what_runs_behind_a_chat_counts_while_the_core_sees_it(deck):
    a = deck.chat(A, ago=60)
    behind = {"effective_activity": True, "background_agent_count": 1}
    deck.runs(a, A, seen_ago=3600, **behind)
    deck.with_core()
    state = deck.state(a)
    assert (state.word, state.why, state.turn_open) == (Word.WORKING, Why.OTHERS, False)
    deck.runs(a, A)
    deck.look()
    assert (deck.state(a).word, deck.state(a).why) == (Word.RESTING, Why.FINISHED)


def test_a_chat_that_the_core_does_not_run_goes_by_its_file(deck):
    a, b = deck.chat(A, user("go"), ago=11), deck.chat(B)
    deck.runs(b, B)
    deck.save("UPDATE core_chats SET worker_key = NULL, known = 0, view = NULL")
    deck.with_core()
    assert deck.state(a).why is Why.WENT_QUIET  # no record of it at all
    assert (deck.state(b).why, deck.state(b).confirmed) == (Why.FINISHED, True)
    # One whose program it cannot reach is not known, and never at rest.
    deck.save("UPDATE core_chats SET worker_key = 'w', view = '{}'")
    deck.with_core()
    assert deck.state(b).word is Word.NOT_KNOWN


def test_a_joined_chat_has_the_cores_word_by_its_old_address(deck):
    a = deck.chat(A)
    deck.other.claim(Kind.NEXT, "next", A)
    b = deck.chat(B, user("go"), ago=20)
    deck.runs(b, B, **turn(1200))
    assert deck.other.tie("next", B) == a
    deck.with_core()
    assert (deck.state(a).word, deck.state(a).session) == (Word.WORKING, B)
    deck.runs(b, B)
    deck.look()
    assert deck.state(a).word is Word.RESTING


def test_a_failed_read_of_the_cores_records_keeps_the_picture(deck, monkeypatch):
    a = deck.chat(A)
    deck.runs(a, A, **turn(5))
    deck.with_core()
    deck.runs(a, A)
    with monkeypatch.context() as patched, pytest.raises(NotRead):
        patched.setattr(records, "_names", lambda kind: ["no_such_column"])
        deck.look()
    assert deck.table.old_since and deck.state(a).word is Word.WORKING
    deck.look()
    assert deck.table.old_since is None and deck.state(a).word is Word.RESTING


def test_the_present_session_is_read_also_when_an_earlier_one_was(deck):
    """An old chat's earlier session, just read or written, tells nothing of the present one."""
    a = deck.chat(A)
    deck.look()
    deck.other.claim(Kind.NEXT, "next", A)
    deck.write(B, user("old words"), DONE, ago=30 * 24 * 60)
    deck.other.tie("next", B)
    deck.look()
    row = deck.table.one(a).row
    assert deck.table._file(A).facts and deck.table._file(B).facts
    assert row.state.word is Word.RESTING


def test_the_word_reaches_an_open_page_by_the_bell(deck):
    a = deck.chat(A, user("go"), ago=30)
    deck.runs(a, A)
    deck.with_core()

    async def run():
        async with following(deck.table):
            while deck.state(a).word is not Word.WORKING:
                turned = deck.table.turned
                await asyncio.to_thread(deck.runs, a, A, **turn(5))
                await asyncio.wait_for(turned.wait(), 5)

    asyncio.run(run())
