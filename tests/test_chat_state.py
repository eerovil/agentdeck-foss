"""What a chat is doing (#6719); names follow Acceptance v2 there."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest

from agentdeck.chat_state import (
    Asked,
    CoreSays,
    End,
    FileSays,
    NoCore,
    State,
    Turn,
    Why,
    Word,
    Work,
    down_the_family,
    judge,
)
from agentdeck.chats import NOT_KNOWN, Chat, ChatSession, Question, Report

A, B = "claude_code:main:a", "claude_code:alt:b"
NOW = datetime.now(UTC)
ASKS, WORKING, LIMITED, FAILED, RESTING = list(Word)[:5]


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


JUST_UNDER = ago(10) + timedelta(seconds=30)
QUESTION = Asked("Shall I?", ago(5))
OPEN = Turn(ago(30))
DONE = Turn(ago(30), ago(3), End.FINISHED)


def ended(how: End, limit_until: datetime | None = None) -> Turn:
    return Turn(ago(30), ago(3), how, limit_until)


def a_chat(*sessions: str, report: Report | None = None) -> Chat:
    return Chat(
        id="chat",
        created_at=ago(60),
        addresses=(),
        sessions=tuple(ChatSession(key, ago(60), None, None, None, True) for key in sessions),
        titles=(),
        pull_request_links=(),
        issue_links=(),
        reports=(report,) if report else (),
        questions=(),
        opened={},
        hidden={},
        person_wrote_at=None,
        origin=None,
        starts=(),
        helper_of=None,
        helpers=(),
        moves=NOT_KNOWN,
    )


@dataclass(frozen=True)
class Case:
    name: str
    word: Word
    why: Why
    turn: Turn = DONE
    core: bool = True  # False: started in a terminal
    life_at: datetime = ago(3)
    question: Asked | None = None
    holds: bool = True
    report: str | None = None
    report_at: datetime = ago(1)
    sent_at: datetime | None = None
    in_file: tuple[Work, ...] = ()
    helpers: tuple[Work, ...] = ()
    job_since: datetime | None = None
    background: bool = False  # a command of its own that the core confirms

    def new(self, now: datetime = NOW) -> State:
        report = Report(A, self.report, "", self.report_at) if self.report else None
        file = FileSays(self.life_at, self.turn, None, self.turn.opened_at, self.in_file)
        core: CoreSays | NoCore = NoCore.NOT_ITS
        if self.core:
            core = CoreSays(
                A,
                self.turn,
                self.life_at,
                self.question,
                self.holds,
                (Work(ago(50), ago(50), sure=True),) if self.background else (),
                self.sent_at,
            )
        elif self.question:
            file = replace(file, question=self.question)
        jobs = [Work(self.job_since, self.job_since, sure=True)] if self.job_since else []
        return judge(
            a_chat(A, report=report), {A: file}, core, now, helpers=self.helpers, jobs=jobs
        )


ALIVE = Work(ago(40), JUST_UNDER)
SILENT = Work(ago(40), ago(10))
SENT, TURN, OTHERS = Why.SENT, Why.TURN, Why.OTHERS

CASES = [
    Case("s1 just sent", WORKING, SENT, sent_at=ago(0.1)),
    Case("s1 sent just under 10 minutes ago", WORKING, SENT, life_at=ago(20), sent_at=JUST_UNDER),
    Case("s1 sent 10 minutes ago", RESTING, Why.FINISHED, life_at=ago(20), sent_at=ago(10)),
    Case("s1 sent beside a question", WORKING, SENT, OPEN, question=QUESTION, sent_at=ago(1)),
    Case("s2 asks", ASKS, Why.QUESTION, OPEN, question=QUESTION),
    Case("s2 asks in a terminal", ASKS, Why.QUESTION, OPEN, core=False, question=QUESTION),
    Case("s2 asks, a job runs", ASKS, Why.QUESTION, OPEN, question=QUESTION, job_since=ago(2)),
    Case("s2 asks, a helper works", ASKS, Why.QUESTION, OPEN, question=QUESTION, helpers=(ALIVE,)),
    Case("s2 asks and goes on", WORKING, TURN, OPEN, question=QUESTION, holds=False),
    Case("s2 asked and ended", ASKS, Why.QUESTION, question=QUESTION, holds=False),
    Case("s4 needs the person", ASKS, Why.REPORT, report="waiting"),
    Case("s4 needs the person, goes on", WORKING, TURN, OPEN, report="waiting"),
    Case("s4 needs the person, a helper works", ASKS, Why.REPORT, report="waiting",
         helpers=(ALIVE,)),
    Case("s4 finished", RESTING, Why.FINISHED, report="finished"),
    Case("s5 a helper in the file, just under 10 minutes", WORKING, OTHERS, life_at=ago(20),
         in_file=(ALIVE,)),
    Case("s5 a helper in the file, 10 minutes", RESTING, Why.FINISHED, life_at=ago(20),
         in_file=(SILENT,)),
    Case("s5 a helper chat, just under 10 minutes", WORKING, OTHERS, helpers=(ALIVE,)),
    Case("s5 a helper chat, 10 minutes", RESTING, Why.FINISHED, helpers=(SILENT,)),
    Case("s6 a job waits for an hour", WORKING, OTHERS, job_since=ago(60)),
    Case("s7 a limit", LIMITED, Why.LIMIT, ended(End.LIMITED, NOW + timedelta(hours=1))),
    Case("s7 a failure", FAILED, Why.FAILURE, ended(End.FAILED)),
    Case("s7 a failure, a helper works", WORKING, OTHERS, ended(End.FAILED), helpers=(ALIVE,)),
    Case("s7 stopped", RESTING, Why.STOPPED, ended(End.STOPPED)),
    Case("s7 finished", RESTING, Why.FINISHED),
    Case("s8 a terminal, just under 10 minutes", WORKING, TURN, OPEN, core=False,
         life_at=JUST_UNDER),
    Case("s8 a terminal, 10 minutes", RESTING, Why.WENT_QUIET, OPEN, core=False, life_at=ago(10)),
    Case("s6 a background command, silent for long", WORKING, OTHERS, life_at=ago(50),
         background=True),
    Case("s11 two helpers, one of them silent for 9 minutes", WORKING, OTHERS,
         helpers=(Work(ago(40), ago(9)), Work(ago(5), NOW))),
    Case("s11 a job beside a helper", WORKING, OTHERS, job_since=ago(50),
         helpers=(Work(ago(60), ago(9)),)),
    Case("s11 asks in a terminal, a sign of life", ASKS, Why.QUESTION, OPEN, core=False,
         question=QUESTION, life_at=ago(3)),
    # A server left running would hide for ever that the chat asks.
    Case("s4 needs the person, a background command runs", ASKS, Why.REPORT, report="waiting",
         background=True),
    # "Stuck" is the chat page's own word.
    Case("s8 the core confirms a silent turn", WORKING, TURN, OPEN, life_at=ago(25)),
]  # fmt: skip


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_the_rule(case):
    state = case.new()
    assert (state.word, state.why) == (case.word, case.why)
    if case.question:
        assert state.question == "Shall I?"


def test_s1_a_message_that_was_sent_says_how_long_it_counts():
    state = Case("", WORKING, SENT, sent_at=ago(4)).new()
    assert state.since == ago(4) and state.until == ago(4) + timedelta(minutes=10)
    assert not state.turn_open


def moved(first: FileSays, second: FileSays | None, core=NoCore.NOT_ITS) -> State:
    files = {A: first} | ({B: second} if second else {})
    return judge(a_chat(A, B), files, core, NOW)


def test_s3_questions_of_an_earlier_session():
    asked = FileSays(ago(5), OPEN, QUESTION)
    assert moved(asked, FileSays()).question == "Shall I?"  # moved, and nothing done there yet
    assert moved(asked, None).question == "Shall I?"
    assert moved(asked, None, CoreSays(B)).word is ASKS
    for later in (Turn(ago(2)), Turn(ago(2), ago(1), End.FINISHED)):
        assert moved(asked, FileSays(ago(1), later)).question is None
    # The core tells of a turn there, and its file has not.
    for file in (None, FileSays()):
        there = moved(asked, file, CoreSays(B, Turn(ago(1))))
        assert (there.word, there.question) == (WORKING, None)
    answered = FileSays(ago(5), DONE)
    assert moved(answered, FileSays()).question is None


def test_s3_a_saved_question_counts_when_no_file_tells_of_a_turn():
    """Found in the real records: the agent program had emptied the file of an old chat."""
    saved = Question(A, "Shall I?", "interaction", ago(500), 5, 5, A, None, None)
    chat = replace(a_chat(A), questions=(saved,))
    state = judge(chat, {A: FileSays()}, NoCore.NOT_ITS, NOW)
    assert (state.word, state.question, state.since) == (ASKS, "Shall I?", ago(500))
    unread = judge(chat, {}, NoCore.NOT_ITS, NOW)
    assert (unread.word, unread.confirmed) == (ASKS, False)
    told = judge(chat, {}, CoreSays(A, Turn(ago(1))), NOW)
    assert (told.word, told.question) == (WORKING, None)
    assert judge(chat, {A: FileSays(ago(1), DONE)}, NoCore.NOT_ITS, NOW).word is RESTING
    answered = replace(chat, questions=(replace(saved, answered_line=6),))
    assert judge(answered, {A: FileSays()}, NoCore.NOT_ITS, NOW).word is RESTING


def test_s4_a_report_ends_when_a_message_reaches_the_agent():
    file = FileSays(ago(1), DONE, message_at=ago(2))
    for at, word in ((ago(2), ASKS), (ago(2.1), RESTING)):
        chat = a_chat(A, report=Report(A, "waiting", "", at))
        assert judge(chat, {A: file}, CoreSays(A, DONE), NOW).word is word
    # Also one that reached the session it moved to.
    chat = replace(a_chat(A, B), reports=(Report(A, "waiting", "", ago(4)),))
    files = {A: FileSays(ago(5), DONE, message_at=ago(6)), B: file}
    assert judge(chat, files, NoCore.NOT_ITS, NOW).word is RESTING


def test_s5_work_goes_up_to_every_parent_and_a_loop_ends():
    parent_of = {"helper": "chat", "its helper": "helper", "chat": None, "gone": "nobody"}
    order = list(down_the_family(list(parent_of), parent_of))
    assert [chat for chat, _ in order] == ["its helper", "helper", "chat", "gone"]
    assert dict(order)["chat"] == ("helper",)
    file = {A: FileSays(ago(1), OPEN)}
    lowest = judge(a_chat(A), file, NoCore.NOT_ITS, NOW)
    middle = judge(a_chat(A), {A: FileSays(ago(9), DONE)}, CoreSays(A), NOW, helpers=[lowest.work])
    top = judge(a_chat(A), {A: FileSays(ago(9), DONE)}, CoreSays(A), NOW, helpers=[middle.work])
    assert (top.word, top.why, top.turn_open, top.life_at) == (WORKING, OTHERS, False, ago(1))
    assert top.until == ago(1) + timedelta(minutes=10) and lowest.turn_open

    # A helper that the core confirms counts however silent it is, for as long as the core does.
    silent = judge(a_chat(A), {}, CoreSays(A, OPEN, ago(25)), NOW)
    parent = judge(a_chat(A), {}, CoreSays(A, DONE), NOW, helpers=[silent.work])
    assert (parent.word, parent.until) == (WORKING, None)
    unread = judge(a_chat(A), {}, NoCore.UNREAD, NOW, before=silent)
    assert unread.word is Word.NOT_KNOWN and unread.work is None
    asks = judge(a_chat(A), {}, CoreSays(A, OPEN, question=QUESTION), NOW, helpers=[silent.work])
    assert asks.others.sure
    assert judge(a_chat(A), {}, NoCore.UNREAD, NOW, before=asks).work is None

    loop = dict(down_the_family("abc", {"a": "b", "b": "c", "c": "a"}))
    assert set(loop) == set("abc") and sum(map(len, loop.values())) == 2
    assert dict(down_the_family("a", {"a": "a"})) == {"a": ()}
    many = [str(n) for n in range(5000)]
    assert len(list(down_the_family(many, dict(zip(many, many[1:], strict=False))))) == 5000


def test_s5_a_helper_without_any_time_does_not_count():
    helper = Work(None, None)
    case = Case("", RESTING, Why.FINISHED, helpers=(helper,))
    assert case.new().word is RESTING and case.new().others is None


def test_s6_a_job_counts_for_as_long_as_the_queue_has_it():
    state = Case("", WORKING, OTHERS, job_since=ago(60)).new()
    assert state.until is None and state.work.sure and not state.turn_open
    beside = Case("", ASKS, Why.QUESTION, OPEN, question=QUESTION, job_since=ago(60)).new()
    assert beside.others.sure and beside.turn_open


def test_s9_what_cannot_be_read_never_rests():
    chat = a_chat(A)
    for core in (NoCore.NOT_ITS, NoCore.LOST, NoCore.UNREAD):
        state = judge(chat, {}, core, NOW)
        assert (state.word, state.confirmed) == (Word.NOT_KNOWN, False)
    # A file that was read before, and can not be now.
    file = FileSays(ago(3), DONE, confirmed=False)
    state = judge(chat, {A: file}, NoCore.NOT_ITS, NOW)
    assert (state.word, state.confirmed) == (RESTING, False)
    # The core knows the chat, and its file is not there yet.
    assert judge(chat, {}, CoreSays(A, OPEN, ago(1)), NOW).word is WORKING
    assert judge(chat, {}, CoreSays(A), NOW).why is Why.NO_TURN


def test_s9_without_the_core_the_last_answer_stands_for_a_while():
    file = {A: FileSays(ago(4), OPEN)}
    working = judge(a_chat(A), file, CoreSays(A, OPEN, ago(4)), NOW)
    assert working.confirmed and working.until is None

    def later(minutes: float, before: State, files=file) -> State:
        now = NOW + timedelta(minutes=minutes)
        return judge(a_chat(A), files, NoCore.UNREAD, now, before=before)

    still = later(5.9, working)
    assert (still.word, still.confirmed) == (WORKING, False)
    assert still.until == ago(4) + timedelta(minutes=10)
    assert later(6, still).word is Word.NOT_KNOWN
    written = {A: FileSays(NOW + timedelta(minutes=5), OPEN)}
    assert later(6, still, written).word is WORKING
    asks = Case("", ASKS, Why.QUESTION, OPEN, question=QUESTION).new()
    assert (later(600, asks).word, later(600, asks).confirmed) == (ASKS, False)


def test_s8_a_process_that_ended_without_a_word():
    file = {A: FileSays(ago(1), OPEN)}
    state = judge(a_chat(A), file, CoreSays(A), NOW)  # the core knows of no open turn
    assert (state.word, state.why, state.confirmed) == (RESTING, Why.WENT_QUIET, True)
    state = judge(a_chat(A), {A: FileSays(ago(10), OPEN)}, NoCore.NOT_ITS, NOW)
    assert (state.why, state.confirmed, state.turn_open) == (Why.WENT_QUIET, False, False)


@pytest.mark.parametrize(
    ("first", "second", "speaks"),
    [
        (ago(5), ago(1), B),
        (ago(1), ago(5), A),  # handed back to the earlier account
        (ago(1), None, B),  # just moved, nothing done there yet
        (ago(1), ago(1), B),
    ],
)
def test_s10_which_session_speaks(first, second, speaks):
    files = {A: FileSays(first, DONE), B: FileSays(second, DONE if second else Turn())}
    chat = a_chat(A, B)
    assert judge(chat, files, NoCore.NOT_ITS, NOW).session == speaks
    assert judge(chat, files, CoreSays(A, DONE), NOW).session == A  # the core's word counts

    from agentdeck.chat_identity import LegStanding, working_leg

    # The deck steers the same one.
    steered = working_leg([LegStanding(A, True, first), LegStanding(B, True, second)])
    assert steered.key == speaks


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_s11_an_answer_holds_until_the_moment_it_names(case):
    state = case.new()
    if state.until is None:
        assert case.new(NOW + timedelta(days=1)) == state
        return
    assert state.until > NOW
    assert case.new(state.until - timedelta(microseconds=1)) == state
    assert case.new(state.until) != state
