"""Pending events (#4303): deck notes a chat gets with its next message, without being woken."""

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from chat_rows import give_chats
from public_copy import shipped
from told_texts import pages

from agentdeck.agent_guide.pages import fingerprints
from agentdeck.config import InjectConfig
from agentdeck.core.door import Door
from agentdeck.core.records import NOT_KNOWN, NOT_SENT
from agentdeck.db import Db
from agentdeck.models import Account, Capability, InjectResult, Session, SessionStatus
from agentdeck.pending_events import (
    GUIDE_NOTE_WINDOW,
    NOTES_END,
    NOTES_HEADING,
    PendingEvents,
    guide_note,
    split_notes,
    with_notes,
)
from agentdeck.saving import ANY_NUMBER, Statement, Step
from agentdeck.web.core_page import CoreMessages

CHAT = "chat-a"


class Provider:
    """Starts chats, or answers each start with the next of ``answers``."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.started: list[str] = []

    def can_start_session(self, account):
        return True

    async def start_session(self, account, cwd, message, *, timeout_s, **_kwargs):
        self.started.append(message)
        return self.answers.pop(0) if self.answers else InjectResult(True)


def deck(tmp_path, chats=None, **limits):
    """The notes and the messages over one database, as the app wires them; a second call on
    the same ``tmp_path`` is the deck after a restart."""
    db = Db(tmp_path / "control.db")
    chats = chats or {"codex:test:sid": CHAT}

    def chats_of(session_key):
        return [chats[session_key], session_key] if session_key in chats else [session_key]

    notes = PendingEvents(db, chats_of)
    door = Door(tmp_path / "control.db")
    for session_key, chat_id in chats.items():
        sid = session_key.rpartition(":")[2]
        row = (chat_id, "codex:test", sid, sid)
        columns = "(id, account, session, worker_key)"
        insert = f"INSERT OR IGNORE INTO core_chats {columns} VALUES (?, ?, ?, ?)"
        with ThreadPoolExecutor(1) as beside:  # a save may not run on a loop's own thread
            step = Step((Statement(insert, row, ANY_NUMBER),))
            beside.submit(door.saver.save, step).result()
    config = InjectConfig(enabled=True, **limits)
    return notes, CoreMessages(door, chats.__getitem__, config, pending_events=notes)


def session(tmp_path, sid="sid"):
    account = Account("codex:test", "codex", "test", tmp_path)
    return account, Session(
        f"codex:test:{sid}",
        account.key,
        sid,
        SessionStatus.IDLE,
        capabilities=frozenset({Capability.INJECT}),
    )


async def send(service, text, *, sid="sid", tmp_path, action=None, becomes=None):
    """What the chat is given for this message, which then ends as ``becomes``."""
    account, chat = session(tmp_path, sid)
    action = action or uuid.uuid4().hex
    result = await service.start(account, chat, Provider(), text, client_action_id=action)
    assert result.accepted, result.reason
    if becomes:
        end = Statement("UPDATE core_sends SET state = ? WHERE id = ?", (becomes, action), 1)
        await asyncio.to_thread(service.door.saver.save, Step((end,)))
    row = await asyncio.to_thread(service.door.send_of, action)
    return with_notes(row.notes, row.text)


async def test_a_message_carries_two_notes_first_in_order_and_only_once(tmp_path):
    notes, service = deck(tmp_path)
    assert notes.add(CHAT, "n1", "Review passed at abc.")
    assert notes.add(CHAT, "n2", "Deploy landed.")
    assert notes.add(CHAT, "n1", "Review passed at abc."), "the same note twice is one"

    first = await send(service, "How is it going?", tmp_path=tmp_path)
    assert first == with_notes(["Review passed at abc.", "Deploy landed."], "How is it going?")
    assert first.startswith(NOTES_HEADING) and first.endswith(f"{NOTES_END}\n\nHow is it going?")
    assert first.index("1. Review passed") < first.index("2. Deploy landed")
    assert await send(service, "And now?", tmp_path=tmp_path) == "And now?", "a note is sent once"
    assert notes.waiting(CHAT) == []


async def test_a_continued_leg_of_the_chat_carries_its_notes(tmp_path):
    """Continuing a chat on a new session (Continue, or a usage move) is the same chat."""
    notes, service = deck(tmp_path)
    notes.add(CHAT, "n1", "Review passed.")
    account, _ = session(tmp_path)
    refused = Provider(InjectResult(False, "at_capacity"))

    async def start(provider, text, action):
        result = await service.start_new(
            account,
            provider,
            tmp_path,
            text,
            client_action_id=action,
            origin="continue",
            source_session_key="codex:test:sid",
        )
        assert result.accepted
        return await service.new_start_answer(account.key)

    await start(refused, "carry on", "c1")
    assert refused.started == [with_notes(["Review passed."], "carry on")]
    assert [note["id"] for note in notes.waiting(CHAT)] == ["n1"], "a refused start: back"

    leg = Provider(InjectResult(True, session_id="leg-two"))
    await start(leg, "carry on", "c2")
    assert leg.started == [with_notes(["Review passed."], "carry on")]
    assert notes.waiting(CHAT) == []

    # The deck chat's next leg after an idle hour is the same chat (#5227): it carries them.
    notes.add(CHAT, "n3", "agentdeck#5227: All in.")
    idle = Provider(InjectResult(True, session_id="deck-two"))
    await service.start_new(
        account,
        idle,
        tmp_path,
        "Any news?",
        client_action_id="c3",
        origin="deck_chat",
        source_session_key="codex:test:sid",
    )
    await service.new_start_answer(account.key)
    assert idle.started == [with_notes(["agentdeck#5227: All in."], "Any news?")]
    assert notes.waiting(CHAT) == []

    # A brand-new chat is not a continuation and takes nothing.
    notes.add(CHAT, "n2", "Deploy landed.")
    fresh = Provider(InjectResult(True, session_id="other"))
    await service.start_new(account, fresh, tmp_path, "new work", origin="new")
    await service.new_start_answer(account.key)
    assert fresh.started == ["new work"]


async def test_a_message_that_was_not_sent_gives_its_notes_to_the_next_but_never_to_a_command(
    tmp_path,
):
    notes, service = deck(tmp_path)
    notes.add(CHAT, "n1", "Review passed.")
    told = with_notes(["Review passed."], "first")
    assert await send(service, "first", tmp_path=tmp_path, becomes=NOT_SENT) == told
    # A slash command would stop being one with anything in front of it.
    assert await send(service, "/compact", tmp_path=tmp_path) == "/compact"
    assert [note["id"] for note in notes.waiting(CHAT)] == ["n1"]
    told = with_notes(["Review passed."], "second")
    assert await send(service, "second", tmp_path=tmp_path) == told


async def test_a_message_that_may_have_arrived_keeps_its_notes(tmp_path):
    """Only what is known not to be sent gives its notes back: the next message must not
    repeat what the chat may have read."""
    notes, service = deck(tmp_path)
    notes.add(CHAT, "n1", "Review passed.")
    await send(service, "first", tmp_path=tmp_path, becomes=NOT_KNOWN)
    assert await send(service, "second", tmp_path=tmp_path) == "second"
    assert notes.waiting(CHAT) == []

    notes.add(CHAT, "n3", "Base merged.")
    account, chat = session(tmp_path)
    start = Provider(InjectResult(False, "spawn failed", session_id="half-started"))
    await service.start_new(
        account, start, tmp_path, "go on", origin="continue", source_session_key=chat.key
    )
    await service.new_start_answer(account.key)
    assert start.started == [with_notes(["Base merged."], "go on")]
    assert notes.waiting(CHAT) == [], "a start that named a session may have written"


async def test_the_same_press_again_changes_nothing_about_its_notes(tmp_path):
    """The deck asks again under the same id when it does not know whether a message was
    saved. It is one message, with the notes that the first try took, or with none."""
    notes, service = deck(tmp_path)
    assert await send(service, "bare", tmp_path=tmp_path, action="m0") == "bare"
    notes.add(CHAT, "n1", "Review passed.")
    told = with_notes(["Review passed."], "hi")
    assert await send(service, "hi", tmp_path=tmp_path, action="m1") == told
    notes.add(CHAT, "n2", "Deploy landed.")

    notes, service = deck(tmp_path)  # the web process restarted; the database stayed
    assert await send(service, "bare", tmp_path=tmp_path, action="m0") == "bare"
    assert await send(service, "hi", tmp_path=tmp_path, action="m1") == told
    assert [note["id"] for note in notes.waiting(CHAT)] == ["n2"]
    told = with_notes(["Deploy landed."], "Next")
    assert await send(service, "Next", tmp_path=tmp_path) == told
    notes.prune(datetime.now(UTC) + timedelta(days=8))  # old snapshots are forgotten


async def test_a_note_for_a_chat_that_gets_no_message_waits_and_reaches_no_other_chat(tmp_path):
    notes, service = deck(tmp_path, chats={"codex:test:sid": CHAT, "codex:test:sid2": "chat-b"})
    notes.add(CHAT, "n1", "Review passed.")
    assert await send(service, "hello b", sid="sid2", tmp_path=tmp_path) == "hello b"
    assert [note["text"] for note in notes.waiting(CHAT)] == ["Review passed."]
    notes.prune()  # pruning forgets delivered notes only
    assert [note["id"] for note in notes.waiting(CHAT)] == ["n1"]


async def test_notes_that_would_make_the_message_too_long_wait_for_the_next_one(tmp_path):
    notes, service = deck(tmp_path, max_message_chars=400)
    notes.add(CHAT, "n1", "short note")
    notes.add(CHAT, "n2", "x" * 300)
    assert await send(service, "hi", tmp_path=tmp_path) == with_notes(["short note"], "hi")
    assert [note["id"] for note in notes.waiting(CHAT)] == ["n2"]


def test_a_shown_message_splits_back_into_its_notes_and_itself():
    notes = ["First.\n\nMore of it.", "Second."]
    assert split_notes(with_notes(notes, "Hi\n\nthere")) == (notes, "Hi\n\nthere")
    for own in ("Hi", "", f"What is this?\n\n{with_notes(notes, 'x')}", f"{NOTES_HEADING} cut"):
        assert split_notes(own) == ([], own)


# --- a changed separate guide (#6012) ---


def guide_deck(tmp_path):
    """A deck with one real chat that began before any guide changed."""
    db = Db(tmp_path / "control.db")
    chat = give_chats(db, ["codex:test:sid"])[0].chat_id
    notes, service = deck(tmp_path, {"codex:test:sid": chat, "codex:test:new": "unknown"})
    notes.store.record_guide_texts({"epics": "e1", "waits": "w1"})
    return notes, service, chat


async def test_a_changed_guide_is_told_once_with_the_next_message(tmp_path):
    notes, service, chat = guide_deck(tmp_path)
    assert await send(service, "first run", tmp_path=tmp_path) == "first run"
    notes.store.record_guide_texts({"epics": "e1", "waits": "w1"})
    assert await send(service, "nothing changed", tmp_path=tmp_path) == "nothing changed"

    notes.store.record_guide_texts({"epics": "e2", "waits": "w1", "brand-new": "b1"})
    assert len(service.door.open_sends(chat)) == 2, "a changed guide wakes nothing"
    told = await send(service, "hello", tmp_path=tmp_path)
    assert told == with_notes([guide_note("epics")], "hello")
    assert "GET $AGENTDECK_URL/api/guide/epics" in told

    # A restart on the same text, and the record's prune, do not tell it again.
    notes.store.record_guide_texts({"epics": "e2", "waits": "w1", "brand-new": "b1"})
    notes.prune(datetime.now(UTC) + timedelta(days=20))
    assert await send(service, "again", tmp_path=tmp_path) == "again"

    # Going back to the old text is a change too.
    notes.store.record_guide_texts({"epics": "e1", "waits": "w1", "brand-new": "b1"})
    told = await send(service, "back", tmp_path=tmp_path)
    assert told == with_notes([guide_note("epics")], "back")

    notes.prune(datetime.now(UTC) + GUIDE_NOTE_WINDOW + timedelta(days=1))
    assert not notes.store._conn.execute("SELECT id FROM pending_events").fetchall()


async def test_only_the_newest_note_per_guide_waits(tmp_path):
    notes, service, _chat = guide_deck(tmp_path)
    notes.store.record_guide_texts({"epics": "e2", "waits": "w1"})
    told = await send(service, "one", tmp_path=tmp_path, becomes=NOT_SENT)
    assert told == with_notes([guide_note("epics")], "one")
    notes.store.record_guide_texts({"epics": "e3", "waits": "w2"})
    told = await send(service, "two", tmp_path=tmp_path)
    assert told == with_notes([guide_note("epics"), guide_note("waits")], "two")


async def test_a_chat_begun_after_the_change_gets_no_note(tmp_path):
    notes, _service, _chat = guide_deck(tmp_path)
    notes.store.record_guide_texts({"epics": "e2", "waits": "w1"})
    later = give_chats(notes.store, ["codex:test:new"])[0].chat_id
    assert later != "unknown"
    fresh = PendingEvents(notes.store, lambda key: [later, key])
    assert fresh.claim("codex:test:new", "a1", lambda _notes: True) == []
    # Nor does one no chat row names yet: it has only just begun.
    unnamed = PendingEvents(notes.store, lambda key: [key])
    assert unnamed.claim("codex:test:unnamed", "a2", lambda _notes: True) == []


async def test_a_guide_note_that_cannot_be_made_never_stops_the_message(tmp_path):
    notes, service, _chat = guide_deck(tmp_path)
    notes.store._conn.execute("DROP TABLE guide_texts")
    assert await send(service, "hello", tmp_path=tmp_path) == "hello"


@shipped("src/agentdeck/agent_guide/rules/private/pages/messages.txt")
def test_setting_up_the_mac_tool_or_the_messages_is_not_a_changed_guide(monkeypatch):

    from agentdeck import mac_runner
    from agentdeck.agent_guide import pages as guide

    monkeypatch.setattr(mac_runner, "configured", lambda: False)
    monkeypatch.setattr(guide, "messages_offered", lambda: False)
    off = fingerprints()
    monkeypatch.setattr(mac_runner, "configured", lambda: True)
    monkeypatch.setattr(guide, "messages_offered", lambda: True)
    on = fingerprints()
    assert set(on) == set(pages())
    assert set(on) - set(off) == {"mac-runner", "messages"}
    assert all(on[topic] == off[topic] for topic in off)


def test_a_web_start_records_the_guides_it_serves(tmp_path, monkeypatch):
    from agentdeck import app as app_module
    from agentdeck.config import AppConfig

    monkeypatch.setattr(app_module, "page_fingerprints", lambda: {"epics": "e1"})
    path = tmp_path / "control.db"
    app = app_module.create_app(AppConfig(accounts=[], db_path=path))
    rows = app.state.control_db._conn.execute(
        "SELECT topic, fingerprint, changed_at FROM guide_texts"
    )
    assert [tuple(row) for row in rows] == [("epics", "e1", None)]
