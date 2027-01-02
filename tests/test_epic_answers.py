"""An epic's chat hears that a part's question was answered (#7035, first #5753). The names
e1–e12 are those of that issue's "Acceptance v1"; a5–a13 those of #7058's "Acceptance v2"."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from chat_rows import rests
from test_work_ui import OTHER, WORK, _add, _app, _attention, _insight

from agentdeck import epic_answers
from agentdeck.db import _DELIVERABLE_SCHEDULED_MESSAGE
from agentdeck.epic_answers import epic_asks, tell_asked, tell_epics, tell_moved
from agentdeck.models import (
    Capability,
    InjectResult,
    InteractionQuestion,
    PendingInteraction,
    open_questions_id,
)
from agentdeck.providers import PROVIDERS
from agentdeck.question_answer_store import reserve_form
from agentdeck.questions import OpenQuestion
from agentdeck.saving import Step
from agentdeck.scheduled_messages import ScheduledMessage
from agentdeck.step_questions import FOR_OWNER_NOTE, answer_claims
from agentdeck.wake_on import NeedsYouStop
from agentdeck.web import work_view
from agentdeck.work_message import EPIC_WAKE_TEXT, message_refusal, notice_wake_wanted

EPIC, PART = "claude_code:test:epic", "claude_code:test:part"
QUESTIONS = (
    InteractionQuestion("q1", "Picture", "Which picture?"),
    InteractionQuestion("q2", "Speed", "Which speed?"),
)
BOX = PendingInteraction(
    open_questions_id(("q1", "q2")), "question", "t", "u", "Asks", questions=QUESTIONS,
    dismissible=True,
)  # fmt: skip


class Epic:
    def __init__(self, app, monkeypatch) -> None:
        self.app, self.state, self.db = app, app.state.app_state, app.state.control_db
        self.box, self.unknown = None, False
        _add(app, EPIC, WORK)
        _add(app, PART, OTHER, capabilities=frozenset({Capability.INTERACT}))
        rests(app, EPIC)
        parent = f"https://api.github.com/repos/{WORK.repository}/issues/{WORK.number}"
        self.records = {
            (WORK.repository, WORK.number): {"state": "open"},
            (OTHER.repository, OTHER.number): {"state": "open", "parent": parent},
        }
        app.state.issues.cached_issues = lambda refs: {
            ref: self.records[ref] for ref in refs if ref in self.records
        }
        provider = PROVIDERS["claude_code"]
        monkeypatch.setattr(provider, "pending_interaction", lambda *_: self.box)
        monkeypatch.setattr(provider, "interactions_unknown", lambda *_: self.unknown)
        monkeypatch.setattr(provider, "runtime_unreachable", lambda *_: False)
        self.part, self.epic = map(self.state.chat_identity_key, (PART, EPIC))

    def form(self, answers, *, box=BOX, dismissed=None, settled=True) -> None:
        """What the owner's own form saves, and what its confirmation then does."""
        claims = answer_claims(box, answers, PART, dismissed)
        saver = self.app.state.injector.door.saver
        with ThreadPoolExecutor(1) as beside:
            step = Step(reserve_form(self.part, "answer:1", claims))
            beside.submit(saver.save, step).result()
        if settled:
            self.db.settle_form("answer:1", True)

    def other(self, answers, *, digest="", at=None) -> None:
        """What every other way of answering saves, before it sends the answer."""
        claims = answer_claims(BOX, answers, PART)
        if digest:
            claims = {key: claim._replace(digest=digest) for key, claim in claims.items()}
        assert self.db.claim_answers(self.part, claims, at)[0] is None

    def asks(self) -> None:
        now = datetime.now(UTC)
        self.state._store_open_question(OpenQuestion(EPIC, "Which picture?", now, "reply", 1, 1))

    def notes(self) -> list[str]:
        return [note["text"] for note in self.db.pending_events(self.epic)]

    def wakes(self) -> list[ScheduledMessage]:
        rows = self.db._query("SELECT id FROM scheduled_messages WHERE chat_id = ?", (self.epic,))
        return [self.db.load_scheduled_message(row[0]) for row in rows]


@pytest.fixture
def deck(tmp_path, monkeypatch):
    return Epic(_app(tmp_path), monkeypatch)


async def test_e1_the_running_page_program_tells_a_quiet_epic_once(deck):
    """Through the loop that the app starts, so that dropping the call there fails here."""
    deck.form({"q1": ["Cut out"]})
    loop = asyncio.create_task(deck.app.state.chat_pages.follow())
    try:
        async with asyncio.timeout(8):
            while not deck.notes():
                await asyncio.sleep(0.01)
    finally:
        loop.cancel()
    told = (
        f"The owner answered a question of {OTHER.repository}#{OTHER.number}, a part of your"
        f' epic {WORK.repository}#{WORK.number}: "Which picture?" → "Cut out". Its chat knows,'
        " so do not pass this on or ask the owner it again."
    )
    assert deck.notes() == [told]
    tell_epics(deck.app)
    assert deck.notes() == [told] and deck.wakes() == []
    # Nor is it told again once a message has carried it.
    assert deck.db.claim_pending_events([deck.epic], "send", lambda _: True) == [told]
    tell_epics(deck.app)
    assert deck.notes() == []


@pytest.mark.parametrize("busy", [False, True])
def test_e2_e3_an_asking_or_working_epic_is_woken_unless_a_message_came_first(
    deck, monkeypatch, busy
):
    if busy:
        monkeypatch.setattr(deck.state, "session_has_a_turn_running", lambda key: key == EPIC)
    else:
        deck.asks()
    deck.form({"q1": ["Cut out"]})
    tell_epics(deck.app)
    tell_epics(deck.app)
    (wake,) = deck.wakes()
    assert wake.text == EPIC_WAKE_TEXT and len(deck.notes()) == 1
    assert notice_wake_wanted(deck.db, wake)
    # E3: the owner's own message takes the note along, so the wake is not sent.
    deck.db.claim_pending_events([deck.epic], "owners-message", lambda _: True)
    assert not notice_wake_wanted(deck.db, wake)


def test_e4_a_box_of_two_questions_gives_both_and_one_wake(deck):
    deck.asks()
    deck.form({"q1": ["Cut out"], "q2": ["1.5×"]})
    tell_epics(deck.app)
    first, second = deck.notes()
    assert '"Which picture?" → "Cut out"' in first and '"Which speed?" → "1.5×"' in second
    assert len(deck.wakes()) == 1


def test_e5_a_dismissed_question_is_told_as_closed(deck):
    deck.form({}, dismissed="q1")
    tell_epics(deck.app)
    (note,) = deck.notes()
    assert 'was closed without an answer: "Which picture?".' in note


def test_e6_e7_the_epics_own_answer_and_a_secret_box_are_not_told(deck):
    deck.other({"q1": [f"Cut out{FOR_OWNER_NOTE}o/r#1, …)"]})
    secret = replace(BOX, questions=(QUESTIONS[1], replace(QUESTIONS[0], secret=True)))
    deck.form({"q1": ["hunter2"], "q2": ["1.5×"]}, box=secret)
    tell_epics(deck.app)
    assert deck.notes() == []


@pytest.mark.parametrize(
    "digest, who",
    [
        ("wc-standin:auto:helper:1", "An AI stand-in, not the owner, answered a question"),
        ("wc-standin:1", "The owner approved an AI stand-in's answer to a question"),
        ("board-answer:1", "A comment on the issue answered a question"),
        ("", "Someone, the deck does not know who, answered a question"),
    ],
)
def test_e8_the_note_says_who_answered(deck, digest, who):
    deck.other({"q1": ["Cut out"]}, digest=digest)
    tell_epics(deck.app)
    (note,) = deck.notes()
    assert note.startswith(who)


def test_e9_an_unsettled_answer_waits_and_is_told_later(deck):
    deck.form({"q2": ["1.5×"]}, settled=False)
    deck.other({"q1": ["Cut out"]})
    deck.box = BOX
    tell_epics(deck.app)
    deck.box, deck.unknown = None, True
    tell_epics(deck.app)
    assert deck.notes() == []
    # The question left the box; the other one is still in it.
    deck.box, deck.unknown = replace(BOX, questions=QUESTIONS[1:]), False
    tell_epics(deck.app)
    assert len(deck.notes()) == 1
    deck.db.settle_form("answer:1", True)
    tell_epics(deck.app)
    assert len(deck.notes()) == 2


@pytest.mark.parametrize("why", ["no parent", "closed parent", "one chat"])
def test_e10_no_other_epic_chat_is_told_nothing(deck, why):
    if why == "no parent":
        del deck.records[OTHER.repository, OTHER.number]["parent"]
    elif why == "closed parent":
        deck.records[WORK.repository, WORK.number]["state"] = "closed"
    else:
        _add(deck.app, EPIC)
        deck.state.set_issues(EPIC, ())
        _add(deck.app, PART, OTHER, WORK, capabilities=frozenset({Capability.INTERACT}))
    deck.form({"q1": ["Cut out"]})
    tell_epics(deck.app)
    assert deck.db._query("SELECT 1 FROM pending_events") == []


def test_e11_words_the_provider_drops_stay_out(deck):
    deck.form({"q1": ["Stuck?"]})
    tell_epics(deck.app)
    (note,) = deck.notes()
    assert "Stuck?" not in note and "was settled. Read what was decided in its chat." in note


@pytest.mark.parametrize("age, told", [(-1, True), (0, False), (1, False)])
def test_e12_an_answer_is_looked_at_for_an_hour(deck, monkeypatch, age, told):
    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(epic_answers, "datetime", Clock)
    deck.other({"q1": ["Cut out"]}, at=now - epic_answers.LOOK_BACK - timedelta(seconds=age))
    tell_epics(deck.app)
    assert bool(deck.notes()) is told


def test_a_reviewers_chat_that_moved_last_is_not_told_instead(deck, monkeypatch):
    starts = {WORK.work_id: (deck.epic, EPIC), OTHER.work_id: (deck.part, PART)}
    monkeypatch.setattr(
        deck.db, "controller_start", lambda repo, n: starts[f"github_issue:{repo}#{n}"]
    )
    for work in (WORK, OTHER):
        key = f"claude_code:test:review{work.number}"
        _add(deck.app, key, work, last_activity=datetime.now(UTC))
    deck.form({"q1": ["Cut out"]})
    tell_epics(deck.app)
    assert len(deck.notes()) == 1


def asked(key="q1", *, chats=(), asks="box", words="Which picture?", more=()) -> NeedsYouStop:
    return NeedsYouStop(
        OTHER.work_id, "needs_answer", "Needs answer", "Trial", "", "", "", words, 1.0,
        chats=chats, asks=asks, question_key=key, also_asking=more,
    )  # fmt: skip


def test_a5_a_parts_question_wakes_its_epic_once(deck):
    for _pass in range(2):
        tell_asked(deck.app, [asked()])
    (wake,) = deck.wakes()
    assert wake.chat_id == deck.epic and wake.id.startswith("epic-wake:asked:")
    part = f"{OTHER.repository}/{OTHER.number}"
    assert f"{OTHER.source_key} (Trial), a part of your epic {WORK.source_key}" in wake.text
    assert '"Which picture?"' in wake.text and f"/api/works/{part}/question" in wake.text
    assert '"for_owner_by": "<your session key>"' in wake.text
    assert "Never pick for them unless they told you to" in wake.text
    # #5829 blocks the old relay's ids for good: these must be ones the deck still delivers.
    assert deck.db._query(
        f"SELECT 1 FROM scheduled_messages WHERE {_DELIVERABLE_SCHEDULED_MESSAGE}"
    )


def test_a_box_wakes_once_per_ask_however_many_of_its_questions_are_left(deck):
    leg = f"{PART}:"
    for left in ("a1.0,a1.1", "a1.1", "b2.0,a1.1", "a1.1"):
        tell_asked(deck.app, [asked(",".join(leg + name for name in left.split(",")))])
    assert len(deck.wakes()) == 2  # a1, then b2 asked while a1 still was


def test_two_untold_asks_in_one_box_wake_once_and_the_older_when_it_is_left(deck):
    for _pass in range(2):
        tell_asked(deck.app, [asked(f"{PART}:b2.0,{PART}:a1.0")])
        assert len(deck.wakes()) == 1
    tell_asked(deck.app, [asked(f"{PART}:a1.0", words="Which speed?")])
    assert sorted("Which speed?" in wake.text for wake in deck.wakes()) == [False, True]


def test_a6_each_question_wakes_by_itself_and_one_without_a_box_says_how(deck):
    tell_asked(deck.app, [asked(more=(asked("text:1", asks="chat", words="Which speed?"),))])
    box, text = sorted(deck.wakes(), key=lambda wake: "Which speed?" in wake.text)
    assert "answer_body" in box.text
    assert "/message with" in text.text and "cannot approve anything" in text.text


def test_a_part_is_left_to_its_epic_only_while_the_epics_chat_has_every_question(deck):
    two = asked(more=(asked("text:1", asks="chat", words="Which speed?"),))

    def left(stop, can_send=lambda _key: True, states=("delivered",)):
        return epic_asks(deck.app, [stop], can_send, states)

    assert not left(two)  # not told yet
    tell_asked(deck.app, [asked()])
    assert not left(asked()) and left(asked(), states=("scheduled",)) == {OTHER.work_id}
    with deck.db._lock, deck.db._conn as conn:
        conn.execute("UPDATE scheduled_messages SET state = 'delivered'")
    assert left(asked()) == {OTHER.work_id}
    assert not left(two)  # its second question is not there yet
    assert not left(asked(), can_send=lambda _key: False)
    assert not left(asked(asks=""))  # a permission, not a question
    deck.records[WORK.repository, WORK.number]["state"] = "closed"
    assert not left(asked())


@pytest.mark.parametrize("why", ["no parent", "closed epic", "own chat", "no name", "no question"])
def test_a8_no_epic_to_tell_or_no_question_wakes_nobody(deck, why):
    stop = asked()
    if why == "no parent":
        del deck.records[OTHER.repository, OTHER.number]["parent"]
    elif why == "closed epic":
        deck.records[WORK.repository, WORK.number]["state"] = "closed"
    else:
        stop = {
            "own chat": asked(chats=(deck.epic,)),
            "no name": asked(""),
            "no question": asked(asks=""),
        }[why]
    tell_asked(deck.app, [stop])
    assert deck.wakes() == []


def test_a12_a_question_the_provider_would_drop_is_still_delivered(deck):
    tell_asked(deck.app, [asked(words="Stuck?")])
    (wake,) = deck.wakes()
    assert '"stuck?"' in wake.text and message_refusal(deck.state, deck.epic, wake.text) is None


def test_a13_a_wake_that_was_not_stored_is_sent_by_the_next_pass(deck, monkeypatch):
    messages = deck.app.state.scheduled_messages
    with monkeypatch.context() as broken:
        broken.setattr(messages, "schedule", lambda _message: None)
        tell_asked(deck.app, [asked()])
    assert deck.wakes() == []
    tell_asked(deck.app, [asked()])
    assert len(deck.wakes()) == 1


def moved(deck, *events, merged_s=None, pull="acme/app#9") -> None:
    """The Controller's own rows: ``events`` are (event, seconds ago)."""
    now = datetime.now(UTC)

    def ago(seconds):
        return (now - timedelta(seconds=seconds)).isoformat()

    with deck.db._lock, deck.db._conn as conn:
        for event, seconds in events:
            conn.execute(
                "INSERT INTO work_lifecycle(work_id, event, at) VALUES (?, ?, ?)",
                (OTHER.work_id, event, ago(seconds)),
            )
        if merged_s is not None:
            conn.execute(
                "INSERT INTO work_actions VALUES ('wc-merge:1', ?, 'wc_merge', ?, ?, 'done', ?)",
                (OTHER.work_id, ago(merged_s), ago(merged_s), f'{{"pull": "{pull}"}}'),
            )


@pytest.mark.parametrize("age, told", [(55, False), (60, True), (3590, True), (3601, False)])
def test_a9_a_merge_wakes_the_epic_after_a_minute_and_within_an_hour(deck, age, told):
    moved(deck, ("started", 9000), merged_s=age)
    tell_moved(deck.app)
    tell_moved(deck.app)
    wakes = deck.wakes()
    assert len(wakes) == told
    assert all("merged acme/app#9 and its Work goes on" in wake.text for wake in wakes)


def test_a10_a_work_that_finished_with_its_merge_sends_no_merge_wake(deck):
    moved(deck, ("started", 9000), ("completed", 80), merged_s=90)
    tell_moved(deck.app)
    assert deck.wakes() == []
    # Reopened since: that is the news, and the old merge is none.
    moved(deck, ("reopened", 70))
    tell_moved(deck.app)
    (wake,) = deck.wakes()
    assert "was reopened" in wake.text


def test_a_merge_after_a_reopen_wakes_the_epic(deck):
    moved(deck, ("started", 9000), ("completed", 8000), ("reopened", 7000), merged_s=90)
    tell_moved(deck.app)
    (wake,) = deck.wakes()
    assert "merged acme/app#9" in wake.text


def test_one_chat_running_both_the_part_and_the_epic_is_not_woken(deck):
    _add(deck.app, EPIC)
    deck.state.set_issues(EPIC, ())
    _add(deck.app, PART, OTHER, WORK, capabilities=frozenset({Capability.INTERACT}))
    moved(deck, ("started", 9000), merged_s=90)
    tell_moved(deck.app)
    assert deck.db._query("SELECT 1 FROM scheduled_messages") == []


async def test_a11_a_reopened_part_wakes_the_epic_once(deck):
    """Through the loop that the app starts, as in e1."""
    moved(deck, ("started", 9000), ("completed", 8000), ("reopened", 90))
    loop = asyncio.create_task(deck.app.state.chat_pages.follow())
    try:
        async with asyncio.timeout(8):
            while not deck.wakes():
                await asyncio.sleep(0.01)
    finally:
        loop.cancel()
    tell_moved(deck.app)
    (wake,) = deck.wakes()
    assert f"{OTHER.source_key}, a part of your epic {WORK.source_key}, was reopened" in wake.text


async def test_the_main_chat_gives_the_owners_answer_and_no_other_chat_can(deck, monkeypatch):
    """What the wake tells the epic's chat to send is accepted, also after a reviewer's chat
    of the epic moved last; the answer says who gave it, so the epic is not told of it."""
    starts = {WORK.work_id: (deck.epic, EPIC), OTHER.work_id: (deck.part, PART)}
    monkeypatch.setattr(
        deck.db, "controller_start", lambda repo, n: starts[f"github_issue:{repo}#{n}"]
    )
    reviewer = "claude_code:test:review"
    _add(deck.app, reviewer, WORK, last_activity=datetime.now(UTC))
    deck.box = BOX
    monkeypatch.setattr(PROVIDERS["claude_code"], "live_interaction", lambda *_: deck.box)
    overview = SimpleNamespace(open_parents={OTHER.work_id: WORK.work_id})
    deck.app.state.work_overview = SimpleNamespace(current=AsyncMock(return_value=overview))
    send = AsyncMock(return_value=InjectResult(True))
    monkeypatch.setattr(PROVIDERS["claude_code"], "answer_interaction", send)
    body = {"interaction_id": BOX.id, "answers": {"q1": ["Cut out"], "q2": ["1.5x"]}}
    transport = httpx.ASGITransport(app=deck.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        url = f"/api/sessions/{PART}/interaction"
        refused = await client.post(url, json={**body, "for_owner_by": reviewer})
        assert refused.status_code == 403 and send.await_count == 0
        answered = await client.post(url, json={**body, "for_owner_by": EPIC})
    assert answered.status_code == 200, answered.text
    assert f"{FOR_OWNER_NOTE.strip()} {WORK.source_key}" in str(send.await_args)
    deck.box = None
    tell_epics(deck.app)
    assert deck.notes() == []


async def test_the_top_bar_leaves_a_parts_question_to_its_epic_once_told(deck, monkeypatch):
    """Through the real Works pass: shown until the epic's chat has the wake, then hidden
    there and in the deck chat's list, and shown again if that chat takes no messages."""
    now = datetime.now(UTC)
    _add(deck.app, PART, OTHER, last_activity=now, question="Which picture?")
    rests(deck.app, PART)
    deck.state._store_open_question(OpenQuestion(PART, "Which picture?", now, "reply", 1, 1))
    await work_view.load_work_overview(deck.app)  # a first pass calls nothing new
    _attention(deck.app, _insight(PART))
    takes = {"messages": True}
    monkeypatch.setattr(work_view, "_can_send", lambda _app: lambda _key: takes["messages"])

    async def shown():
        overview = await work_view.load_work_overview(deck.app)
        listed = {row["ref"] for row in needs_you(overview)}
        top = {row.card.work_id for row in work_view.needs_you_menu(overview).rows}
        assert (OTHER.work_id in top) == (OTHER.source_key in listed)
        return overview, OTHER.work_id in top

    def needs_you(overview):
        return work_view.needs_you_rows(overview, skip=overview.epic_asked)[0]

    overview, before = await shown()
    assert before
    tell_asked(deck.app, work_view.needs_you_stops(overview, deck.state.chat_identity_key))
    assert (await shown())[1]  # on its way, not there yet
    with deck.db._lock, deck.db._conn as conn:
        conn.execute("UPDATE scheduled_messages SET state = 'delivered'")
    overview, after = await shown()
    assert not after
    assert OTHER.work_id in {row.card.work_id for row in overview.front.needs_you_works}
    # A question with no name yet, a permission or a Merge press beside it keeps the part.
    (row,) = [r for r in overview.front.needs_you_works if r.card.work_id == OTHER.work_id]
    (item,) = row.card.attention
    for more, actions, kept in (
        ((), (), False),
        ((replace(item, question_key="", question_ids=()),), (), True),
        ((replace(item, asks=""),), (), True),
        ((), ("merge",), True),
    ):
        beside = replace(
            row,
            card=replace(row.card, attention=(item, *more)),
            attention=replace(row.attention, actions=(*row.attention.actions, *actions)),
        )
        seen = replace(overview, front=replace(overview.front, needs_you=(beside,)))
        hidden = work_view._epic_asked(deck.app, seen, {"delivered"})
        assert hidden == (frozenset() if kept else {OTHER.work_id})
    takes["messages"] = False
    assert (await shown())[1]
