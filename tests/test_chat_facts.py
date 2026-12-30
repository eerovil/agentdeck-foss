"""A program's copies of what is saved about chats (#6721); names follow its Acceptance.

``OlderDeck`` stands for an older version: it saves with its own code and rings no bell."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from older_deck import OlderDeck

from agentdeck import chat_facts as module
from agentdeck.chat_facts import Follower, SaveLine
from agentdeck.chats import By, Chats, Question, Seen
from agentdeck.db import Db
from agentdeck.models import IssueRef, PullRequestRef, Session, SessionStatus
from agentdeck.saving import NotRead, NotSaved
from agentdeck.state import AppState
from agentdeck.transcript_rollbacks import HIDDEN

A, B = "claude_code:main:a", "claude_code:main:b"
T0 = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


class Deck:
    """A new version that has loaded its copies, beside an old one."""

    def __init__(self, path) -> None:
        self.path = path
        self.old = OlderDeck(path)
        self.old.ensure_session_chats([A, B])
        self.start()

    def start(self) -> None:
        self.state = AppState(db=Db(self.path))
        self.line = self.state.saves
        for key in (A, B):
            self.state.update_session(session(key))
        self.follower = Follower(self.state, self.line)

    def old_saves(self) -> None:
        """All six facts of V1, and what comes with a chat besides."""
        old, chat = self.old, self.old.chat_for_session(A).chat_id
        old.record_generated_title(A, "New name", "", "user")
        old.record_delegated_session(B, "a")
        old.record_session_attention_report(A, "waiting", "Look")
        old._write(
            "INSERT INTO session_open_questions (session_key, question, asked_at, source,"
            " asked_seq, observed_seq) VALUES (?, 'Which?', ?, 'interaction', 4, 4)",
            (A, T0.isoformat()),
        )
        old.record_session_opened(A, T0)
        old.note_person_message(chat, T0.isoformat())
        old.record_session_token("secret", A)
        old.record_session_pull_request(A, PullRequestRef("o/r", 1, "w"))
        old.record_session_issue(A, IssueRef("o/r", 2))
        old.record_transcript_rollback(A, 3, 5)

    def titles(self) -> dict[str, str]:
        return {title.session: title.text for title in self.line.chats.facts().titles}

    def shown(self) -> dict:
        state, now = self.state, self.state.sessions[A]
        return {
            "title": now.generated_title,
            "helper": (state.sessions[B].is_delegated, state.recorded_delegation_parents.get(B)),
            "report": (report := state.attention_report_for(A)) and report.detail,
            "question": now.question,
            "opened": state.chat_last_opened(A),
            "person": state.person_message_at([state.chat_identity_key(A)]),
            "token": state.session_tokens.get("secret"),
            "pulls": [(ref.number, ref.work_id) for ref in now.pull_requests],
            "issues": [ref.number for ref in now.issues],
            "hidden": HIDDEN.hides(A, 4),
        }


def session(key: str) -> Session:
    account, _, id = key.rpartition(":")
    return Session(key, account, id, SessionStatus.IDLE)


NEW = {
    "title": "New name", "helper": (True, "a"), "report": "Look", "question": "Which?",
    "opened": T0, "person": T0, "token": A, "pulls": [(1, "w")], "issues": [2], "hidden": True,
}  # fmt: skip


@pytest.fixture(autouse=True)
def saves_at_once():
    """Not here: these tests are about saves that are still in the line."""


@pytest.fixture
def deck(tmp_path):
    made = Deck(tmp_path / "deck.db")
    yield made
    HIDDEN.replace_all(())
    made.state.db.close()
    made.old.close()


async def _until(done) -> None:
    for _ in range(400):
        if done():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("it never came")


async def test_v1_v2_what_the_old_version_saves_late_shows_without_a_bell(deck):
    assert not any(value for name, value in deck.shown().items() if name != "helper")
    deck.old_saves()
    with deck.state.bus.subscribe("sessions", "attention_reports", "session_opened") as told:
        await deck.follower.look()
        assert deck.shown() == NEW
        topics = set()
        while (event := told.get_nowait()) is not None:
            topics.add(event[0])
    assert topics == {"sessions", "attention_reports", "session_opened"}
    revision = deck.state.sessions_revision
    await deck.follower.look()
    assert deck.state.sessions_revision == revision  # nothing new, so no page is told


@pytest.mark.parametrize("breaks", ["at the start", "while it listens"])
async def test_v2_without_a_working_bell_a_wake_still_shows_what_is_saved(
    deck, monkeypatch, caplog, breaks
):
    listened = []

    class Broken:
        def __init__(self, *_) -> None:
            listened.append(self)
            if breaks == "at the start":
                raise OSError("no more watches")

        def watch(self, *_):
            raise RuntimeError("the watch broke")

    monkeypatch.setattr("agentdeck.saving.RustNotify", Broken)
    monkeypatch.setattr(module, "RETRY_AT_MOST_S", 0.01)
    following = asyncio.create_task(deck.follower.follow())
    await _until(lambda: len(listened) > 1)  # it also listens again
    deck.old_saves()
    deck.follower.wake()
    await _until(lambda: deck.shown() == NEW)
    assert "cannot listen for saves about chats" in caplog.text
    following.cancel()
    await asyncio.wait([following])


async def test_v1_what_the_old_version_takes_away_goes_away(deck):
    deck.old_saves()
    await deck.follower.look()
    deck.old.forget("generated_titles", A)
    deck.old.forget("session_attention_reports", A)
    deck.old.forget("session_open_questions", A)
    deck.old.forget("session_pull_requests", A)
    deck.old.forget("session_issues", A)
    await deck.follower.look()
    gone = {"title": None, "report": None, "question": None, "pulls": [], "issues": []}
    assert deck.shown() == NEW | gone


async def test_v2_v3_a_failed_read_is_made_again_and_nothing_is_missed(deck, monkeypatch):
    monkeypatch.setattr(module, "RETRY_S", 0.001)
    deck.old_saves()
    read, fails = deck.line.chats.chats, [True, True]

    def chats(ids):
        if fails:
            fails.pop()
            raise NotRead("busy")
        return read(ids)

    monkeypatch.setattr(deck.line.chats, "chats", chats)
    with pytest.raises(NotRead):
        await deck.follower.look()
    assert deck.shown()["title"] is None
    await deck.follower.catch_up()  # fails once more first
    assert not fails and deck.shown() == NEW


@pytest.mark.parametrize("when", ["before listening", "while reading", "after"])
async def test_v4_a_save_at_any_moment_of_the_start_shows(deck, monkeypatch, when):
    other = Chats(deck.path)
    if when == "before listening":
        await asyncio.to_thread(other.name, A, "Now", By.PERSON)
    elif when == "while reading":
        await asyncio.to_thread(other.name, A, "Early", By.PERSON)
        read, once = deck.line.chats.tokens_of, []

        def tokens_of(sessions):
            if not once:
                once.append(other.name(A, "Now", By.PERSON))  # after the chat was read
            return read(sessions)

        monkeypatch.setattr(deck.line.chats, "tokens_of", tokens_of)
    task = asyncio.create_task(deck.follower.follow())
    if when == "after":
        await asyncio.sleep(0.05)
        await asyncio.to_thread(other.name, A, "Now", By.PERSON)
    await _until(lambda: deck.state.sessions[A].generated_title == "Now")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    other.close()


async def test_a_look_never_puts_back_what_this_program_has_just_changed(deck, monkeypatch):
    """Its own save lands while the follower reads."""
    state, titles = deck.state, []
    deck.old.record_generated_title(A, "Old", "", "agent")
    deck.old.record_session_issue(A, IssueRef("o/r", 1))
    read, once = deck.line.chats.tokens_of, []
    loop = asyncio.get_running_loop()

    async def change():
        state.set_generated_title(A, "Mine", "", "user")
        state.set_issues(A, [IssueRef("o/r", 9)])

    def tokens_of(sessions):
        if not once:
            once.append(1)
            asyncio.run_coroutine_threadsafe(change(), loop).result()
        return read(sessions)

    monkeypatch.setattr(deck.line.chats, "tokens_of", tokens_of)
    take_in = state.take_in
    monkeypatch.setattr(
        state, "take_in",
        lambda *a: (take_in(*a), titles.append(state.sessions[A].generated_title)),
    )  # fmt: skip
    await deck.follower.look()
    assert once and set(titles) == {"Mine"}
    assert [ref.number for ref in state.issues_for(A)] == [9]
    assert deck.titles() == {A: "Mine"}


async def test_a_look_leaves_a_chat_alone_while_a_save_of_it_waits(deck, monkeypatch):
    deck.old.record_generated_title(A, "Old", "", "agent")
    state, read, shown = deck.state, deck.line.chats.tokens_of, []
    loop, go, take_in = asyncio.get_running_loop(), threading.Event(), state.take_in

    async def change():
        deck.line.put((), lambda _: go.wait(5))  # the database is slow
        state.set_generated_title(A, "Mine", "", "user")

    def tokens_of(sessions):
        if not go.is_set():
            asyncio.run_coroutine_threadsafe(change(), loop).result()
        return read(sessions)

    def after(*args):
        take_in(*args)
        shown.append(state.sessions[A].generated_title)
        go.set()

    monkeypatch.setattr(deck.line.chats, "tokens_of", tokens_of)
    monkeypatch.setattr(state, "take_in", after)
    await deck.follower.look()
    assert set(shown) == {"Mine"} and len(shown) == 2


@pytest.mark.parametrize("why", ["refused", "failed"])
async def test_a_title_that_was_not_saved_is_taken_back(deck, monkeypatch, why):
    """Refused: the person named the chat in another program, which rang no bell."""
    deck.old.record_generated_title(A, "Early", "", "agent")
    follow = asyncio.create_task(deck.follower.follow())
    await _until(lambda: deck.state.sessions[A].generated_title == "Early")
    await asyncio.sleep(0.05)  # nothing rings from here on
    if why == "refused":
        deck.old.record_generated_title(A, "The person's", "", "user")
    else:
        full = sqlite3.OperationalError("disk is full")
        monkeypatch.setattr(deck.line.chats, "name", lambda *_a, **_k: _raise(NotSaved(full)))
    assert deck.state.set_generated_title(A, "The agent's", "", "agent")
    assert deck.state.sessions[A].generated_title == "The agent's"
    saved = "The person's" if why == "refused" else "Early"
    await _until(lambda: deck.state.sessions[A].generated_title == saved)
    follow.cancel()
    await asyncio.gather(follow, return_exceptions=True)


def _raise(error):
    raise error


SAVES = {
    "opened": lambda state: state.mark_session_opened(A, at=T0),
    "seen": lambda state: state.replace_account_sessions("claude_code:main", [_renamed()]),
    "title cleared": lambda state: state.clear_generated_title(A, "user"),
}


def _renamed() -> Session:
    now = session(A)
    now.title = "from the file"
    return now


@pytest.mark.parametrize("name", SAVES)
async def test_v27_a_locked_database_holds_up_no_page(deck, name):
    deck.old.record_generated_title(A, "Name", "", "user")
    await deck.follower.look()
    other = sqlite3.connect(deck.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    began = time.monotonic()
    SAVES[name](deck.state)
    assert deck.titles()  # a page that reads
    assert time.monotonic() - began < 0.2  # it would be 5 s
    other.execute("ROLLBACK")
    other.close()
    await deck.line.saved((), lambda _: None)
    assert {
        "opened": lambda: deck.line.chats.facts().opened == {A: T0},
        "seen": lambda: deck.line.chats.chat_of(A).sessions[0].file_title == "from the file",
        "title cleared": lambda: deck.titles() == {},
    }[name]()


async def test_v27_a_late_clear_does_not_take_the_newer_title(deck):
    deck.state.set_generated_title(A, "First", "", "user")
    deck.state.clear_generated_title(A, "user")
    deck.state.set_generated_title(A, "Second", "", "user")
    await deck.follower.look()
    assert deck.state.sessions[A].generated_title == "Second"
    assert deck.titles() == {A: "Second"}


async def test_a_save_that_the_caller_waits_for_shows_only_when_saved(deck, monkeypatch):
    def name(*_args, **_kwargs):
        raise NotSaved("full")

    monkeypatch.setattr(deck.line.chats, "name", name)
    with pytest.raises(NotSaved):
        await deck.state.save_generated_title(A, "Name", "", "agent")
    assert deck.state.sessions[A].generated_title is None
    monkeypatch.undo()
    assert await deck.state.save_generated_title(A, "Name", "", "agent")
    assert deck.titles() == {A: "Name"}
    assert not await deck.state.drop_generated_title(B, "agent")
    assert await deck.state.drop_generated_title(A, "agent")
    assert deck.titles() == {}


def test_a_stopping_program_makes_the_saves_that_wait(tmp_path):
    Db(tmp_path / "deck.db").close()
    line = SaveLine(tmp_path / "deck.db")
    line.chats.saw([Seen(A, "claude_code:main", None, None, None)])
    line.put((), lambda _: time.sleep(0.05))
    line.put((A,), lambda chats: chats.opened(A, at=T0))
    line.close()
    kept = Chats(tmp_path / "deck.db")
    assert kept.chat_of(A).opened_at == T0
    kept.close()


async def test_the_read_mark_never_goes_back(deck):
    deck.state.mark_session_opened(A, at=T0)
    deck.old.record_session_opened(A, T0 - timedelta(hours=1))
    await deck.follower.look()
    assert deck.state.chat_last_opened(A) == T0


async def test_a_question_moves_with_the_chat_it_was_asked_in(deck):
    asked = Question(A, "Which?", "interaction", T0, 4, 9, B, 8, B)
    await asyncio.to_thread(deck.line.chats.ask, asked)
    await deck.follower.look()
    held = deck.state.open_questions[A]
    [saved] = deck.line.chats.facts().questions
    assert (held.asked_at, held.answered_seq, held.answered_session_key) == (
        saved.asked_at, saved.answered_line, saved.answered_session,
    ) == (T0, 8, B)  # fmt: skip


async def test_v13_what_a_caller_waits_for_shows_only_once_it_is_saved(deck):
    state, held = deck.state, threading.Event()
    deck.line.put((), lambda _: held.wait(5))  # another save before it in the line
    first = asyncio.create_task(state.sure(lambda: state.add_issue(A, IssueRef("o/r", 1))))
    second = asyncio.create_task(state.sure(lambda: state.add_issue(A, IssueRef("o/r", 2))))
    gone = asyncio.create_task(state.sure(lambda: state.add_issue(B, IssueRef("o/r", 3))))
    await asyncio.sleep(0)
    gone.cancel()  # whoever asked has left; the save is made all the same
    await asyncio.sleep(0)
    assert state.issues_for(A) == () and deck.line.waiting() == {A, B}
    held.set()
    await asyncio.gather(first, second)
    assert [ref.number for ref in state.issues_for(A)] == [1, 2]
    await deck.follower.look()
    assert [ref.number for ref in state.issues_for(B)] == [3] and not deck.line.waiting()
