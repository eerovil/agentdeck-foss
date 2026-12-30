"""What a chat waits for, from the core's rows and the clock (#6694, the shape of #6701)."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from agentdeck.core import records, waits, waking
from agentdeck.core.door import Door
from agentdeck.saving import Statement, Step

ACCOUNT = "claude_code:test"
UNKNOWN = ("not known", "not known", None, None)


class Core:
    """The rows as a living runner left them."""

    def __init__(self, door: Door) -> None:
        self.door, self.now = door, time.time()
        door.saver.save(records.choose_mode(records.NEW))
        self.write(
            "INSERT INTO core_chats (id, account, worker_key, session, role, known)"
            " VALUES ('c1', ?, 'w-c1', 's-c1', 'primary', 1)",
            ACCOUNT,
        )
        self.write("INSERT INTO core_joined (account, alive_at) VALUES (?, ?)", ACCOUNT, self.now)

    def write(self, words: str, *values) -> None:
        self.door.saver.save(Step((Statement(words, values, 1),)))

    def sent(self, state: str, kind: str = "message") -> None:
        """Written 9 s ago, changed now, with a minute left."""
        self.door.send("m1", chat="c1", text="hello", sender="me")
        self.write(
            "UPDATE core_sends SET state = ?, kind = ?, created_at = ?, changed_at = ?,"
            " deadline_at = ?",
            state, kind, self.now - 9, self.now, self.now + 60,
        )  # fmt: skip

    def waits(self, after: float = 0.0, chat: str = "c1") -> list[tuple]:
        """Who, kind, since and until, the times as seconds from now."""

        def from_now(at: float | None) -> int | None:
            return None if at is None else round(at - self.now)

        found = waits.of_chat(self.door.saver, chat, self.now + after)
        assert all(wait.thing for wait in found)
        return [(one.who, one.kind, from_now(one.since), from_now(one.until)) for one in found]


@pytest.fixture
def core(tmp_path):
    return Core(Door(tmp_path / "deck.db"))


def test_a_resting_chat_waits_for_nothing(core):
    assert core.waits() == [] and core.door.waits("c1") == []


@pytest.mark.parametrize("kind", ["message", "answer", "start", "wake-up"])
def test_a_waiting_row_is_the_decks_until_its_deadline(core, kind):
    core.sent("waiting", kind)
    assert core.waits(59) == [("deck", kind, -9, 60)]
    # Its end needs no runner and no page: the clock alone says that it is over.
    assert core.waits(60) == core.waits(61) == []
    core.write("UPDATE core_sends SET state = 'handing over'")
    assert core.waits(61) == [("deck", kind, -9, None)], "it may have reached the agent"


def test_an_unread_message_is_the_agents_and_then_the_persons(core):
    core.sent("taken")
    assert core.waits(299) == [("agent", "unread", 0, 300)]
    assert core.waits(300) == [("person", "unread", 300, None)]
    core.write("UPDATE core_chats SET working_since = ?", core.now)
    assert core.waits(301) == [("agent", "unread", 0, None)], "a working chat may still read it"


def test_a_message_that_may_have_arrived_is_the_persons_until_put_away_or_sent_again(core):
    core.sent("not known")
    assert core.waits() == [("person", "not known", 0, None)]
    core.door.send("m2", chat="c1", text="hello", sender="me")
    core.write("UPDATE core_sends SET state = 'read', again_of = 'm1' WHERE id = 'm2'")
    assert core.waits() == []


def test_a_chat_that_crashed_on_its_wake_up_waits_for_a_look(core):
    core.sent("not sent", "wake-up")
    assert core.waits() == []
    core.write("UPDATE core_sends SET reason = ?", waking.LOOPED)
    assert core.waits() == [("person", "wake-up", 0, None)]


def test_a_question_and_what_was_left_running(core):
    box = {"open_questions": {"id": "q1", "asked_at": core.now - 5}}
    core.write("UPDATE core_chats SET question = 'q1', view = ?", json.dumps(box))
    assert core.waits() == [("person", "question", -5, None)]
    core.write(
        "UPDATE core_chats SET question = NULL, view = NULL, background = 2, last_end_at = ?",
        core.now - 3,
    )
    assert core.waits() == [("program", "background", -3, None)]


def test_what_the_core_cannot_tell_is_a_wait_of_its_own(core, monkeypatch):
    assert core.waits(chat="nobody") == [UNKNOWN]
    core.write("UPDATE core_joined SET alive_at = ?", core.now - 3600)
    core.sent("waiting")
    assert core.waits() == [("deck", "message", -9, 60), UNKNOWN]
    assert core.waits(60) == [UNKNOWN]
    core.write("UPDATE core_sends SET kind = 'start'")
    assert core.waits() == [("deck", "start", -9, 60)], "a chat that starts has no contact yet"
    core.write("UPDATE core_chats SET view = 'no json'")
    core.write("UPDATE core_joined SET alive_at = ?", core.now)
    assert core.waits() == [("deck", "start", -9, 60), UNKNOWN]
    core.write("UPDATE core_sends SET state = 'not known', kind = 'message'")
    assert core.waits() == [("person", "not known", 0, None), UNKNOWN]


def work_rows(core, after, monkeypatch):
    from types import SimpleNamespace

    from agentdeck.web import work_view

    if after:
        core.write("UPDATE core_joined SET alive_at = ?", core.now + after)
    monkeypatch.setattr(waits.time, "time", lambda: core.now + after)
    member = SimpleNamespace(chat_id="c1", direct=True)
    other = SimpleNamespace(chat_id="other", direct=False)
    work = SimpleNamespace(memberships=[member, other, member])
    return work_view.core_waits(core.door, work)


def test_unknown_delivery_needs_the_person_even_while_working(core, monkeypatch):
    from test_work_waits import NEEDS_YOU, shown

    core.sent("not known")
    core.write("UPDATE core_chats SET working_since = ?", core.now)
    (wait,) = work_rows(core, 0, monkeypatch)
    assert wait.who == "person"
    assert shown(wait, working_count=1)[1].section == NEEDS_YOU


@pytest.mark.parametrize("age", [299, 300, 301])
def test_unread_changes_whose_turn_it_is_at_five_minutes(core, monkeypatch, age):
    from test_work_waits import IN_PROGRESS, NEEDS_YOU, shown

    core.sent("taken")
    (wait,) = work_rows(core, age, monkeypatch)
    assert shown(wait)[1].section == (IN_PROGRESS if age < 300 else NEEDS_YOU)
    if age < 300:
        assert wait.until.timestamp() == pytest.approx(core.now + 300, rel=0, abs=1e-6)
    core.write("UPDATE core_chats SET working_since = ?", core.now)
    assert work_rows(core, age, monkeypatch)[0].who == "agent"


@pytest.mark.parametrize("age", [299, 301])
@pytest.mark.parametrize("end", ["read", "dismissed"])
def test_settled_message_leaves_the_work_list(core, monkeypatch, age, end):
    core.sent("taken")
    assert work_rows(core, age, monkeypatch)
    core.write("UPDATE core_sends SET state = ?", end)
    assert not work_rows(core, age, monkeypatch)


def test_missing_contact_is_an_unnamed_wait(core, monkeypatch):
    core.write("DELETE FROM core_joined")
    (wait,) = work_rows(core, 0, monkeypatch)
    assert wait.who == ""


def test_only_direct_chats_add_to_existing_waits_in_new_mode(core, monkeypatch):
    from types import SimpleNamespace

    from test_work_waits import JOB, shown

    from agentdeck.web import work_view

    core.sent("waiting")
    (wait,) = work_rows(core, 0, monkeypatch)
    assert wait.who == "deck" and wait.kind == "message"
    assert shown(wait, JOB)[1].waits
    assert work_view.core_waits(None, SimpleNamespace()) == []


async def test_a_send_alone_or_a_silent_runner_refreshes_both_pages(core, monkeypatch):
    from agentdeck.web import core_page

    seen = []

    async def turns(database):
        yield
        yield
        await asyncio.to_thread(core.sent, "not known")
        yield
        await asyncio.to_thread(core.write, "UPDATE core_sends SET state = 'dismissed'")
        yield
        monkeypatch.setattr(waits.time, "time", lambda: core.now + records.ALIVE_FOR_S + 1)
        yield

    monkeypatch.setattr(core_page, "rings", turns)
    await core_page.watch_waits(
        core.door, lambda: seen.append([w.who for w in core.door.waits("c1")])
    )
    assert seen == [[], ["person"], [], ["not known"]]
