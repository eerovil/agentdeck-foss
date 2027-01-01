"""An epic's chat hears that a part's question was answered (#7035, first #5753). The names
e1–e12 are those of the issue's "Acceptance v1"."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from chat_rows import rests
from test_work_ui import OTHER, WORK, _add, _app

from agentdeck import epic_answers
from agentdeck.epic_answers import tell_epics
from agentdeck.models import (
    Capability,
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
from agentdeck.work_message import EPIC_WAKE_TEXT, notice_wake_wanted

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
