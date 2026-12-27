"""One stored message goes to one agent and is sent by one process (#5625)."""

import asyncio
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_scheduled_messages import _held_html, _HeldInjector

from agentdeck import scheduled_messages as scheduled
from agentdeck.db import Db
from agentdeck.inject import InjectionStatus, QueuedMessage
from agentdeck.models import (
    Capability,
    InjectResult,
    InteractionQuestion,
    PendingInteraction,
)
from agentdeck.scheduled_messages import (
    AGENT_NOT_LOADED_REASON,
    BATCH_MOVED,
    HOLD_LIMIT,
    MAYBE_SENT_REASON,
    MEMORY_WAKE_MOVED,
    MEMORY_WAKE_SOURCE_PREFIX,
    OLD_AGENT_NOT_LOADED_REASON,
    OUTCOME_LIMIT,
    OUTCOME_LOOK,
    REPEAT_LIMIT,
    RUNTIME_HOLD,
    SCHEDULED_BATCH_PREFIX,
    HeldAnswer,
    HeldAttachment,
    ScheduledMessage,
    ScheduledMessageService,
    owner_exited,
    process_owner,
)

OLD, NEW = "claude_code:test:old", "codex:test:new"


class _Queue(_HeldInjector):
    """Records which agent each message went to."""

    def __init__(self):
        super().__init__()
        self.sent = []
        self.unfinished = set()
        self.hold = None

    async def start(self, _account, session, _provider, text, images=None, **kwargs):
        self.sent.append((session.key, kwargs["client_action_id"]))
        return await super().start(_account, session, _provider, text, images, **kwargs)

    async def wait_for_delivery(self, _session_key):
        if self.hold is not None:
            await self.hold.wait()

    def can_queue(self, session_key):
        return session_key in self.unfinished


class _Deck:
    """A database and the agents' receipts, shared by every process that opens it."""

    def __init__(self, tmp_path, *, moved=True):
        self.path = tmp_path / "agentdeck.db"
        self.store = Db(self.path)
        self.store.ensure_session_chats((OLD,))
        self.chat_id = self.store.chat_for_session(OLD).chat_id
        self.receipts = set()
        self.asked = []
        self.exited = set()
        self.injectable = True
        self.box = None
        if moved:
            self.move()

    def move(self):
        self.store.append_chat_leg(OLD, NEW)

    def save(self, message_id="m1", **fields):
        now = datetime.now(UTC)
        values = {"due_at": now - timedelta(minutes=1), "created_at": now} | fields
        message = ScheduledMessage(message_id, self.chat_id, f"Text {message_id}", **values)
        assert self.store.record_scheduled_message(message) is not None
        return message

    def begun(self, leg, owner="gone", message_id="m1", **fields):
        message = self.save(message_id, **fields)
        assert self.store.claim_scheduled_message(message.id, leg, owner)
        return message

    def edit(self, sql, *values):
        with sqlite3.connect(self.path) as conn:
            conn.execute(sql, values)

    def row(self, message_id="m1"):
        return self.store.load_scheduled_message(message_id)

    def process(self, owner, *loaded, lookup="callback", **kwargs):
        loaded = set(loaded)
        deck = self

        async def delivered(session_id, message_id):
            deck.asked.append((session_id, message_id))
            return (session_id, message_id) in deck.receipts

        async def has_receipt(key, message_id):
            return await delivered(key.split(":", 2)[2], message_id)

        class Provider:
            def delivery_client(self, _account):
                assert lookup != "callback", "a callback result is authoritative"
                return SimpleNamespace(delivered=delivered)

            def runtime_unreachable(self, _account, _session):
                return False

            def interactions_unknown(self, _account):
                return False

            def live_interaction(self, _account, session):
                return deck.box if session.key == OLD else None

            async def answer_live_interaction(self, _account, session, _live, **_kwargs):
                deck.asked.append(("answer", session.key))
                return InjectResult(True)

        def target(leg):
            if leg not in loaded:
                return None
            session = SimpleNamespace(
                key=leg,
                session_id=leg.rsplit(":", 1)[-1],
                capabilities=frozenset({Capability.INJECT}),
            )
            return SimpleNamespace(account=object(), session=session, provider=Provider())

        def current(_chat_id):
            legs = self.store.chat_for_session(OLD).legs
            return next((target(leg) for leg in reversed(legs) if leg in loaded), None)

        def newest(chat_id):
            leg = self.store.newest_chat_leg(chat_id)
            return leg, leg

        injector = _Queue()
        service = ScheduledMessageService(
            self.store,
            injector,
            lambda chat: current(chat) if self.injectable else None,
            **({"resolve_answer_target": target} if lookup != "current" else {}),
            **({"has_receipt": has_receipt} if lookup == "callback" else {}),
            current_session=lambda chat: getattr(current(chat), "session", None),
            chat_leg=newest,
            owner=owner,
            exited=lambda name: name in self.exited,
            **kwargs,
        )
        return SimpleNamespace(service=service, injector=injector, loaded=loaded)


async def _pass(process):
    await process.service.dispatch_due()
    await asyncio.gather(*process.service._chat_tasks.values())


def _time_passes(process, *, limit=False):
    """The next look is due now, and with ``limit`` the ten minutes are over too."""
    now = datetime.now(UTC)
    process.service._looks = dict.fromkeys(process.service._looks, now)
    if limit:
        process.service._give_ups = dict.fromkeys(process.service._give_ups, now)


async def test_a_second_process_leaves_a_send_under_way_alone(tmp_path):
    """A1 and A3, the reported case: the chat moved to a busy Codex agent, and a deck
    that had loaded only the old Claude agent took the row over."""
    deck = _Deck(tmp_path)
    kept = tmp_path / "1-a.upload"
    kept.write_text("x")
    deck.save(hold_reason=RUNTIME_HOLD, attachments=(HeldAttachment(kept, "file"),))
    first, second = deck.process("one", NEW), deck.process("two", OLD)
    first.injector.hold = asyncio.Event()
    await first.service.dispatch_due()
    while not first.injector.sent:
        await asyncio.sleep(0)
    begun = deck.row()
    assert (begun.sent_leg, begun.sent_by) == (NEW, "one")

    await _pass(second)
    # Past the row's own time limit too: its first process still has it.
    deck.edit(
        "UPDATE scheduled_messages SET created_at = ?",
        (datetime.now(UTC) - HOLD_LIMIT * 2).isoformat(),
    )
    _time_passes(second, limit=True)
    await _pass(second)
    assert second.injector.sent == [] and deck.asked == []
    assert deck.row().state == "dispatching" and kept.is_file()
    # Looked at again in a minute, not in a loop.
    wait = second.service.next_due(datetime.now(UTC)) - datetime.now(UTC)
    assert timedelta(seconds=50) < wait <= timedelta(seconds=60)

    first.injector.hold.set()
    await asyncio.gather(*first.service._chat_tasks.values())
    assert first.injector.sent == [(NEW, "m1")]
    assert deck.row().state == "delivered"


async def test_only_one_process_begins_a_waiting_message(tmp_path):
    """A2: the row must still be as it was read."""
    deck = _Deck(tmp_path)
    seen = deck.save()
    newest = (NEW,)
    assert deck.store.claim_scheduled_message("m1", NEW, "one", seen=seen, newest=newest)
    assert not deck.store.claim_scheduled_message("m1", NEW, "two", seen=seen, newest=newest)
    assert deck.row().sent_by == "one"


async def test_the_same_agent_gets_it_again_under_the_same_id(tmp_path):
    """A4: the sender exited, the chat did not move. The agent's receipts refuse a repeat."""
    deck = _Deck(tmp_path)
    deck.begun(NEW)
    first_began = deck.row().sent_at
    deck.exited.add("gone")
    process = deck.process("two", OLD, NEW)
    await _pass(process)
    assert process.injector.sent == [(NEW, "m1")] and deck.asked == []
    row = deck.row()
    assert (row.state, row.sent_by, row.sent_at) == ("delivered", "two", first_began)


@pytest.mark.parametrize("begun", [True, False])
async def test_a_refused_repeat_does_not_claim_that_nothing_was_sent(tmp_path, begun):
    """A4: the first try may have arrived, so only a first refusal reads as not sent."""
    deck = _Deck(tmp_path)
    kept = tmp_path / "1-a.upload"
    kept.write_text("original")
    fields = {"hold_reason": RUNTIME_HOLD, "attachments": (HeldAttachment(kept, "file"),)}
    if begun:
        deck.begun(NEW, **fields)
    else:
        deck.save(**fields)
    deck.exited.add("gone")
    process = deck.process("two", NEW)

    async def refuse(*_args, **_kwargs):
        return InjectResult(False, "sending is turned off")

    process.injector.start = refuse
    await _pass(process)
    expected = MAYBE_SENT_REASON if begun else "sending is turned off"
    assert (deck.row().state, deck.row().reason) == ("failed", expected)
    if begun:
        assert kept.read_text() == "original"
    else:
        assert not kept.exists()


@pytest.mark.parametrize("lookup", ["callback", "resolver"])
@pytest.mark.parametrize("got_it", ["at once", "later", "never"])
async def test_a_message_begun_for_the_old_agent_never_goes_to_the_new_one(
    tmp_path, got_it, lookup
):
    """A5, A6, A7, A8: the old agent's receipt only decides what the person is told."""
    deck = _Deck(tmp_path)
    kept = tmp_path / "1-a.upload"
    kept.write_text("original")
    deck.begun(OLD, hold_reason=RUNTIME_HOLD, attachments=(HeldAttachment(kept, "file"),))
    deck.save("m2")
    deck.exited.add("gone")
    heard = []
    process = deck.process(
        "two", OLD, NEW, lookup=lookup, on_delivered=lambda leg, text: heard.append((leg, text))
    )
    if got_it == "at once":
        deck.receipts.add(("old", "m1"))
    await _pass(process)
    # The chat's next message does not wait for the answer.
    assert process.injector.sent == [(NEW, "m2")]
    if got_it != "at once":
        assert deck.row().state == "dispatching"
        await _pass(process)
        assert deck.asked == [("old", "m1")]  # once a minute, however often it is looked at
        if got_it == "later":
            deck.receipts.add(("old", "m1"))
        _time_passes(process)
        await _pass(process)
        assert len(deck.asked) == 2
        _time_passes(process, limit=True)
        await _pass(process)
    assert process.injector.sent == [(NEW, "m2")]
    row = deck.row()
    if got_it == "never":
        assert (row.state, row.reason) == ("failed", MAYBE_SENT_REASON)
        (shown,) = deck.store.load_visible_scheduled_messages(deck.chat_id)
        html = _held_html(shown)
        assert "1 attachment kept with it" in html
        assert shown.files == [kept] and kept.read_text() == "original"
        assert process.service.cancel(shown.id, deck.chat_id)
        assert not kept.exists()
        assert "May have been sent" in html and "before you send it again" in html
        assert ">Not sent</span>" not in html
    else:
        assert row.state == "delivered"
        assert heard.count((OLD, "Text m1")) == 1


async def test_a_chat_resolver_cannot_prove_delivery_with_the_new_agents_receipt(tmp_path):
    deck = _Deck(tmp_path)
    deck.begun(OLD)
    deck.exited.add("gone")
    deck.receipts.add(("new", "m1"))
    process = deck.process("two", NEW, lookup="current")
    await _pass(process)
    _time_passes(process, limit=True)
    await _pass(process)
    assert deck.asked == [] and process.injector.sent == []
    assert deck.row().reason == MAYBE_SENT_REASON


@pytest.mark.parametrize("receipt", [True, False])
async def test_a_begun_message_is_settled_though_the_new_agent_never_loads(tmp_path, receipt):
    """A10b: the first agent may have it, so it never reads as plainly not sent."""
    deck = _Deck(tmp_path)
    deck.begun(OLD)
    deck.exited.add("gone")
    process = deck.process("two", OLD)
    await _pass(process)
    if receipt:
        deck.receipts.add(("old", "m1"))
    _time_passes(process, limit=True)
    await _pass(process)
    assert process.injector.sent == []
    row = deck.row()
    assert (row.state, row.reason) == (
        ("delivered", None) if receipt else ("failed", MAYBE_SENT_REASON)
    )


async def test_a_late_failure_changes_nothing_once_another_process_has_the_row(tmp_path):
    """A6b: the row, its files and its riders belong to the process named on it."""
    deck = _Deck(tmp_path)
    kept = tmp_path / "1-a.upload"
    kept.write_text("x")
    deck.begun(OLD, attachments=(HeldAttachment(kept, "file"),))
    stale = deck.row()
    assert deck.store.claim_scheduled_message("m1", OLD, "two", seen=stale)
    process = deck.process("three", OLD, NEW)
    assert process.service._fail_mid_send(stale, MAYBE_SENT_REASON) is False
    process.service._delivered(stale, (stale,))
    assert deck.row().state == "dispatching" and kept.is_file()


async def test_a_failed_repeat_keeps_files_and_reports_uncertainty(tmp_path):
    """A4: a repeat may have arrived, so its files must still be there."""
    deck = _Deck(tmp_path)
    kept = tmp_path / "1-a.upload"
    for message_id, expected in (("m1", "the turn failed"), ("m2", MAYBE_SENT_REASON)):
        kept.write_text("x")
        fields = {"hold_reason": RUNTIME_HOLD, "attachments": (HeldAttachment(kept, "file"),)}
        if message_id == "m1":
            deck.save(message_id, **fields)
        else:
            deck.begun(NEW, message_id=message_id, **fields)
        deck.exited.add("gone")
        process = deck.process("two", NEW)
        item = QueuedMessage(
            1, "Text", client_action_id=message_id, state="failed", reason="the turn failed"
        )
        status = InjectionStatus("failed", items=(item,))
        process.injector.status = lambda _key, status=status: status
        await _pass(process)
        row = deck.row(message_id)
        assert (row.state, row.reason) == ("failed", expected)
        assert kept.is_file()


@pytest.mark.parametrize("loaded", [(), (OLD,)])
async def test_an_older_agent_never_stands_in_for_the_newest(tmp_path, loaded):
    """A9, then A10: a message still waiting."""
    deck = _Deck(tmp_path)
    deck.save()
    process = deck.process("one", *loaded)
    await _pass(process)
    assert process.injector.sent == [] and deck.row().state == "scheduled"
    due = process.service.next_due(datetime.now(UTC)) - datetime.now(UTC)
    assert timedelta(0) < due <= OUTCOME_LIMIT
    process.loaded.add(NEW)
    await _pass(process)
    assert process.injector.sent == [(NEW, "m1")]

    process.loaded.discard(NEW)
    deck.save("m2")
    deck.save("m3")
    await _pass(process)
    _time_passes(process, limit=True)
    await _pass(process)
    assert process.injector.sent == [(NEW, "m1")]
    # Each counts its own ten minutes from the start, not one after the other.
    for name in ("m2", "m3"):
        assert deck.row(name).state == "failed"
        assert deck.row(name).reason == AGENT_NOT_LOADED_REASON
    for shown in deck.store.load_visible_scheduled_messages(deck.chat_id):
        assert ">Not sent</span>" in _held_html(shown)


@pytest.mark.parametrize("held", [(), (OLD,)])
@pytest.mark.parametrize("begun", [False, True])
async def test_a_message_brings_back_the_agent_the_deck_let_go(tmp_path, held, begun):
    """#6322 A1, A2, A4: a finished Work's chat is not in memory, and nobody opens it."""
    deck = _Deck(tmp_path)
    deck.begun(NEW) if begun else deck.save()
    deck.exited.add("gone")
    asked = []

    async def load(leg):
        asked.append(leg)
        process.loaded.add(leg)

    process = deck.process("two", *held, load_leg=load)
    await _pass(process)
    assert asked == [NEW]
    assert process.injector.sent == [(NEW, "m1")]
    assert deck.row().state == "delivered"


async def test_gathered_messages_bring_back_their_agent(tmp_path):
    """#6322 A5: the deck chat's messages, which go together."""
    deck = _Deck(tmp_path)
    for name in ("work-message:1", "work-message:2"):
        deck.save(name)

    async def load(leg):
        process.loaded.add(leg)

    process = deck.process("one", OLD, gathers=lambda _chat: True, load_leg=load)
    await _pass(process)
    ((leg, _batch),) = process.injector.sent
    assert leg == NEW


async def test_a_message_cancelled_while_its_agent_loads_is_not_sent(tmp_path):
    """#6322 A6."""
    deck = _Deck(tmp_path)
    deck.save()

    async def load(leg):
        assert process.service.cancel("m1", deck.chat_id)
        process.loaded.add(leg)

    process = deck.process("one", load_leg=load)
    await _pass(process)
    assert process.injector.sent == [] and deck.row().state == "cancelled"


async def test_a_failed_load_is_tried_again_in_a_quiet_chat(tmp_path):
    """#6322 A7: nothing else happens in the chat, so the clock itself must ask again."""
    deck = _Deck(tmp_path)
    deck.save()
    asked = []

    async def load(leg):
        asked.append(leg)
        if len(asked) == 2:
            process.loaded.add(leg)

    process = deck.process("one", load_leg=load)
    await _pass(process)
    assert process.injector.sent == []
    wait = process.service.next_due(datetime.now(UTC)) - datetime.now(UTC)
    assert timedelta(seconds=50) < wait <= OUTCOME_LOOK
    _time_passes(process)
    await _pass(process)
    assert process.injector.sent == [(NEW, "m1")]


async def test_an_agent_that_cannot_be_loaded_ends_as_not_sent(tmp_path):
    """#6322 A3, with a row that failed under the older words, which still shows."""
    deck = _Deck(tmp_path)
    deck.save()
    deck.save("old")
    assert deck.store.fail_waiting_scheduled_message("old", OLD_AGENT_NOT_LOADED_REASON)

    async def load(_leg):
        return None

    process = deck.process("one", load_leg=load)
    await _pass(process)
    assert deck.row().state == "scheduled"
    _time_passes(process, limit=True)
    await _pass(process)
    assert process.injector.sent == []
    assert (deck.row().state, deck.row().reason) == ("failed", AGENT_NOT_LOADED_REASON)
    shown = deck.store.load_visible_scheduled_messages(deck.chat_id)
    assert {row.id for row in shown} == {"m1", "old"}


async def test_an_expired_begun_message_keeps_its_time_to_find_the_receipt(tmp_path):
    """A7 and A15: the hold's 30 minutes do not cut the ten for the old agent short."""
    deck = _Deck(tmp_path)
    long_ago = datetime.now(UTC) - HOLD_LIMIT * 2
    deck.begun(OLD, hold_reason=RUNTIME_HOLD, created_at=long_ago)
    deck.exited.add("gone")
    process = deck.process("two", OLD, NEW)
    await _pass(process)
    assert deck.row().state == "dispatching"
    deck.receipts.add(("old", "m1"))
    _time_passes(process)
    await _pass(process)
    assert process.injector.sent == [] and deck.row().state == "delivered"


async def test_gathered_messages_wait_for_the_newest_agent_too(tmp_path):
    """A9 and A10 for the deck chat, whose messages go together."""
    deck = _Deck(tmp_path)
    for name in ("work-message:1", "work-message:2"):
        deck.save(name)
    process = deck.process("one", OLD, gathers=lambda _chat: True)
    await _pass(process)
    assert process.injector.sent == []
    process.loaded.add(NEW)
    await _pass(process)
    ((leg, batch),) = process.injector.sent
    assert leg == NEW and batch.startswith(SCHEDULED_BATCH_PREFIX)
    assert (deck.row(batch).sent_leg, deck.row(batch).sent_by) == (NEW, "one")


@pytest.mark.parametrize("loaded", [(), (OLD,)])
@pytest.mark.parametrize("outcome", ["receipt", "loads", "unknown"])
async def test_a_begun_message_whose_agent_is_not_loaded_is_settled_in_time(
    tmp_path, loaded, outcome
):
    """A4b and A10b: the agent is still the chat's, but this deck has not loaded it."""
    deck = _Deck(tmp_path)
    deck.begun(NEW)
    deck.exited.add("gone")
    process = deck.process("two", *loaded)
    await _pass(process)
    assert process.injector.sent == [] and deck.row().state == "dispatching"
    assert process.service.next_due(datetime.now(UTC)) is not None
    if outcome == "loads":
        process.loaded.add(NEW)
        await _pass(process)
        assert process.injector.sent == [(NEW, "m1")]
        assert deck.row().state == "delivered"
        return
    if outcome == "receipt":
        deck.receipts.add(("new", "m1"))
        _time_passes(process)
    else:
        _time_passes(process, limit=True)
    await _pass(process)
    assert process.injector.sent == []
    row = deck.row()
    assert (row.state, row.reason) == (
        ("delivered", None) if outcome == "receipt" else ("failed", MAYBE_SENT_REASON)
    )


async def test_a_repeat_waits_for_an_empty_queue_and_stops_at_its_age_limit(tmp_path):
    """A4c and A18: a repeat must not outlast the agent's receipt of the first send."""
    deck = _Deck(tmp_path)
    kept = tmp_path / "1-a.upload"
    kept.write_text("original")
    deck.begun(NEW, hold_reason=RUNTIME_HOLD, attachments=(HeldAttachment(kept, "file"),))
    deck.exited.add("gone")
    process = deck.process("two", NEW)
    process.injector.unfinished.add(NEW)
    await _pass(process)
    assert process.injector.sent == [] and deck.row().state == "dispatching"
    assert process.service.next_due(datetime.now(UTC)) is not None
    process.injector.unfinished.clear()
    # An agent that cannot take a message now is looked at again too, without a limit
    # other than the age.
    deck.injectable = False
    _time_passes(process, limit=True)
    await _pass(process)
    assert deck.row().state == "dispatching"
    assert process.service.next_due(datetime.now(UTC)) is not None
    deck.injectable = True
    deck.edit(
        "UPDATE scheduled_messages SET sent_at = ?",
        (datetime.now(UTC) - REPEAT_LIMIT - timedelta(minutes=1)).isoformat(),
    )
    await _pass(process)
    assert process.injector.sent == []
    assert (deck.row().state, deck.row().reason) == ("failed", MAYBE_SENT_REASON)
    assert kept.read_text() == "original"


async def test_memory_wakes_and_groups_keep_their_agent(tmp_path):
    """A11: they never move, and say what they say today."""
    deck = _Deck(tmp_path)
    deck.begun(OLD, hold_reason=f"{MEMORY_WAKE_SOURCE_PREFIX}{OLD}", message_id="memory-retry:1")
    deck.begun(OLD, hold_reason=f"{SCHEDULED_BATCH_PREFIX}{OLD}\n", message_id="batch:1")
    deck.exited.add("gone")
    process = deck.process("two", OLD, NEW)
    await _pass(process)
    assert process.injector.sent == []
    assert deck.row("memory-retry:1").reason == MEMORY_WAKE_MOVED
    assert deck.row("batch:1").reason == BATCH_MOVED


async def test_a_held_answer_goes_to_the_agent_that_asked_after_a_move(tmp_path):
    """A12: the chat's newest agent has no say, and a live sender is left alone. A message
    ahead of it that waits for an agent not loaded here does not hold it up."""
    deck = _Deck(tmp_path)
    deck.box = PendingInteraction(
        id="tok-1",
        kind="question",
        thread_id="old",
        turn_id=None,
        title="Ship?",
        questions=(InteractionQuestion("q1", "Ship?", "Ship it?", ()),),
    )
    answer = HeldAnswer(OLD, "tok-1", "question", deck.box.fingerprint(), {"q1": ["Yes"]})
    deck.begun(OLD, "one", "answer-1", interaction_answer=answer, hold_reason=RUNTIME_HOLD)
    deck.save("earlier", due_at=datetime.now(UTC) - timedelta(minutes=5))
    process = deck.process("two", OLD)
    await _pass(process)
    assert deck.asked == []
    deck.exited.add("one")
    _time_passes(process)
    await _pass(process)
    assert deck.asked == [("answer", OLD)] and process.injector.sent == []
    assert deck.row("answer-1").state == "delivered"


async def test_a_message_being_sent_at_the_deploy_is_taken_up_by_one_process(tmp_path):
    """A13: nothing is written on such a row."""
    deck = _Deck(tmp_path)
    deck.save()
    assert deck.store.claim_scheduled_message("m1")
    unnamed = deck.row()
    assert unnamed.sent_leg is None
    one, two = deck.process("one", NEW), deck.process("two", OLD)
    assert deck.store.claim_scheduled_message("m1", OLD, "two", seen=unnamed)
    assert not deck.store.claim_scheduled_message("m1", NEW, "one", seen=unnamed)
    await _pass(one)
    assert one.injector.sent == []
    await _pass(two)
    assert two.injector.sent == []  # its agent is not the chat's any more
    assert deck.asked == [("old", "m1")]


def test_a_database_from_before_the_change_opens(tmp_path):
    """A13: the three new columns are added, and old rows read as unnamed."""
    path = tmp_path / "agentdeck.db"
    store = Db(path)
    now = datetime.now(UTC)
    store.record_scheduled_message(ScheduledMessage("m1", "chat-1", "Hi", now, now))
    store.close()
    with sqlite3.connect(path) as conn:
        # Not DROP COLUMN: older SQLite leaves the schema's comments broken after it.
        conn.execute(
            "CREATE TABLE old AS SELECT id, chat_id, message, effort, due_at, created_at,"
            " state, reason, updated_at, hold_reason, attachments, interaction_answer"
            " FROM scheduled_messages"
        )
        conn.execute("DROP TABLE scheduled_messages")
        conn.execute("ALTER TABLE old RENAME TO scheduled_messages")
        conn.execute("DELETE FROM schema_migrations WHERE version = 26")
    row = Db(path).load_scheduled_message("m1")
    assert (row.text, row.sent_leg, row.sent_by, row.sent_at) == ("Hi", None, None, None)


async def test_a_move_before_the_begin_is_seen_and_one_after_it_changes_nothing(tmp_path):
    """A17, and A15: a chat that did not move works as before."""
    deck = _Deck(tmp_path, moved=False)
    process = deck.process("one", OLD, NEW)
    choose = process.service._choose

    def chosen_then_moved(chat_id):
        choice = choose(chat_id)
        if deck.store.newest_chat_leg(chat_id) == OLD:
            deck.move()
        return choice

    deck.save()
    process.service._choose = chosen_then_moved
    await _pass(process)
    assert process.injector.sent == [] and deck.row().state == "scheduled"
    await _pass(process)
    assert process.injector.sent == [(NEW, "m1")]

    (tmp_path / "later").mkdir()
    later = _Deck(tmp_path / "later", moved=False)
    later.save()
    process = later.process("one", OLD, NEW)
    process.injector.hold = asyncio.Event()
    await process.service.dispatch_due()
    while not process.injector.sent:
        await asyncio.sleep(0)
    later.move()
    process.injector.hold.set()
    await asyncio.gather(*process.service._chat_tasks.values())
    await _pass(process)
    assert process.injector.sent == [(OLD, "m1")] and later.row().state == "delivered"


async def test_a_group_is_not_formed_for_an_agent_the_chat_has_left(tmp_path):
    """A17 for a group: the chat's last agent is checked in the step that begins it."""
    deck = _Deck(tmp_path)
    deck.save()
    now = datetime.now(UTC)
    batch = replace(
        ScheduledMessage("batch:1", deck.chat_id, "Both", now, now),
        hold_reason=f"{SCHEDULED_BATCH_PREFIX}{OLD}\n",
        sent_leg=OLD,
        sent_by="one",
    )
    assert not deck.store.form_scheduled_batch(batch, ["m1"], (OLD,))
    assert deck.row("batch:1") is None and deck.row().state == "scheduled"


def test_a_process_is_gone_only_when_that_is_known(monkeypatch):
    """A3 and A4: the same pid with another start time is another process."""
    me = process_owner()
    if me is None:
        pytest.skip("no /proc on this machine")
    boot, pid, started = me.split(":")
    assert pid == str(os.getpid())
    assert not owner_exited(me)
    assert owner_exited(f"{boot}:{pid}:{int(started) + 1}")
    assert owner_exited(f"another-boot:{pid}:{started}")
    assert not owner_exited("not a process")

    def unreadable(_pid):
        raise PermissionError

    def absent(_pid):
        raise FileNotFoundError

    monkeypatch.setattr(scheduled, "_read_start_time", unreadable)
    assert not owner_exited(f"{boot}:{pid}:1")
    monkeypatch.setattr(scheduled, "_read_start_time", absent)
    assert owner_exited(me)
    monkeypatch.setattr(scheduled, "_boot_id", lambda: None)
    assert not owner_exited(me) and process_owner() is None
