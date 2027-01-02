"""One rule for whose turn a Work is (#6701): the scenarios of its Acceptance list."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import permutations
from types import SimpleNamespace

import pytest
from test_work_attention import WORK, _ask
from test_work_controller_view import PARKED, PRESS, _card, _of, _own, _view

from agentdeck import work_chats, work_story, work_tree, work_waits
from agentdeck.wake_on import KIND_TIME, WakeRequest
from agentdeck.web import work_view
from agentdeck.work_attention import NEEDS_ANSWER, READY_FOR_MERGE
from agentdeck.work_story import (
    AGENT_STOPPED,
    FINISHED,
    IN_PROGRESS,
    NEEDS_YOU,
    PART_DONE,
    PART_WAITING,
    PART_WORKING,
    PART_YOU,
    front_row,
    front_sections,
)
from agentdeck.work_waits import SOMETHING, Wait

DRAFT = _view("blocked", ("draft", "o/r#1", "agent", ""))
SOON = datetime.now(UTC) + timedelta(hours=1)
COMMAND = Wait("program", work_waits.COMMAND, "its background run: Compare", None, SOON)
(JOB,) = _own(job_pending=True)
(PARTS,) = _own(open_parts=True)
(RETRY,) = _own(attention=(SimpleNamespace(recovering=True),))
(SCHEDULE,) = _own({"labels": ["scheduled"]})
MAC = Wait("program", work_waits.MAC_COMMAND, "the Mac command you approved", SOON, SOON)
RESTART = Wait("deck", work_waits.RESTART, "the deck's update", None, SOON)
REMINDER, = _of(WakeRequest(
    id="w", session_key="c:a:s", chat_id="c:a:s", kind=KIND_TIME, repository="",
    deadline=SOON.timestamp(), note="the copy",
))  # fmt: skip


def shown(*waits, view=DRAFT, **changed):
    card = replace(_card(view), waits=work_waits.ordered(waits), **changed)
    row = front_row(card, current=True)
    return row.status, row


@pytest.mark.parametrize(
    "wait", [COMMAND, JOB, PARTS, RETRY, SCHEDULE, MAC, RESTART, REMINDER, PARKED]
)
def test_an_idle_agent_waits_for_whatever_it_waits_for_by_name(wait):
    status, row = shown(wait)
    assert (status.headline, row.section, row.waits) == ("Waiting", IN_PROGRESS, True)
    assert wait.what in status.summary


def test_a_parked_work_does_not_read_as_a_request():
    assert shown(PARKED)[0].summary == "Parked until you write."


def test_a_wait_nobody_gave_words_or_an_actor_is_waiting_for_something():
    for wait in (Wait("", "from-the-future"), work_waits.unknown(SOON), Wait("robot", "x")):
        status, row = shown(wait)
        assert status.summary == f"{SOMETHING}." and row.section == IN_PROGRESS
    status, row = shown(Wait("robot", "new", "the moon"))
    assert status.summary == "For the moon."
    # So is a blocker whose actor the page does not know.
    status, row = shown(view=_view("blocked", ("odd", "x", "robot", "turn")))
    assert status.summary == f"{SOMETHING}." and row.section == IN_PROGRESS


def test_a_chat_nobody_can_tell_of_is_said_so_and_never_read_as_stopped():
    status, row = shown(work_waits.not_told())
    assert status.summary == "What its chat is doing is not known."
    assert status.headline == "Not known if its chat is working"
    assert row.section == IN_PROGRESS and row.waits
    assert shown(work_waits.not_told(), JOB)[0] == shown(JOB)[0]
    # The new core says beside it why it cannot tell, as ``work_view.core_waits`` passes it on.
    message = Wait("deck", "message", "a message to reach the agent")
    for why in ("the deck has no contact with this chat", "the deck's records cannot be read"):
        silent = Wait("", "not known", why)
        for order in permutations((silent, work_waits.not_told())):
            assert shown(*order) == (status, replace(row, card=shown(*order)[1].card))
        for order in permutations((silent, work_waits.not_told(), JOB)):
            assert shown(*order)[0] == shown(JOB)[0]
        for order in permutations((silent, work_waits.not_told(), message)):
            assert shown(*order)[0] == shown(message)[0]


def test_an_idle_agent_with_no_wait_has_stopped():
    status, row = shown()
    assert (status.headline, row.section) == (AGENT_STOPPED, NEEDS_YOU)


def test_a_wait_on_the_person_needs_them_whatever_its_kind():
    """#6661: a message the agent never acknowledged is one, before a running turn too."""
    yours = Wait("person", "from-the-future", "you to send it again")
    for changed in ({}, {"working_count": 1}):
        status, row = shown(yours, COMMAND, **changed)
        assert row.section == NEEDS_YOU and row.attention.category == NEEDS_ANSWER
        assert "you to send it again" in status.summary and row.attention.reason
    assert shown(replace(yours, what=""))[1].section == NEEDS_YOU


def test_two_waits_read_the_same_in_any_order_and_one_ending_names_the_other():
    for order in permutations((COMMAND, JOB, work_waits.unknown(SOON), PARTS)):
        assert shown(*order)[0] == shown(COMMAND)[0]
    assert shown(JOB, PARTS)[0] == shown(JOB)[0]
    assert shown(PARTS)[0].summary == "For its open sub-issues."


def test_a_question_an_owners_step_and_a_running_turn_come_before_any_wait():
    for wait in (COMMAND, JOB, REMINDER, work_waits.unknown()):
        assert shown(wait, attention=(_ask(),))[1].section == NEEDS_YOU
        _, row = shown(wait, view=_view("blocked", PRESS, ready=3))
        assert row.attention.category == READY_FOR_MERGE
        status, row = shown(wait, working_count=1)
        assert status.headline == "Working" and work_story.working_now(row)
        status, row = shown(wait, person_items=("Log in.",))
        assert row.section == NEEDS_YOU and status.detail == wait.full_line


@pytest.mark.parametrize("age, going", [(-1, True), (0, False), (1, False)])
def test_a_command_counts_until_its_limit_and_not_at_it(age, going, monkeypatch):
    now = datetime.now(UTC)
    started = now - work_view.BACKGROUND_RUN_LIMIT - timedelta(seconds=age)
    session = SimpleNamespace(
        key="c:a:s",
        parent_session_key=None,
        is_delegated=False,
        initial_prompt="",
        state_unknown=False,
        only_command=False,
        account_key="c:a",
        last_activity=now,
    )
    state = SimpleNamespace(sessions={"c:a:s": session})
    snapshot = SimpleNamespace(legs={}, presentation=None, state=state)
    work = SimpleNamespace(memberships=[SimpleNamespace(chat_id="c:a:s", direct=True)])
    waits = work_view.background_waits(None, snapshot, work, now, {"c:a:s": started})
    assert [wait.kind for wait in waits] == [work_waits.MAC_COMMAND] * going
    assert shown(*waits)[1].section == (IN_PROGRESS if going else NEEDS_YOU)


def _part(number, **changed):
    row = front_row(replace(_card(DRAFT), work_id=f"github_issue:o/r#{number}"), current=True)
    return replace(row, **changed)


def test_every_place_counts_an_epics_parts_the_same():
    asks = _part(1)
    held = _part(2, attention=replace(asks.attention, category="unstarted"))
    closed = _part(3, attention=replace(asks.attention, category="issue_closed"))
    works = _part(4, section=IN_PROGRESS, status=shown(working_count=1)[0])
    waits = _part(5, section=IN_PROGRESS, status=shown(JOB)[0])
    done = _part(6, section=FINISHED)
    parts = (asks, held, closed, works, waits, done)
    ids = frozenset({held.card.work_id})
    kinds = [work_story.part_kind(part, ids) for part in parts]
    assert kinds == [
        PART_YOU, PART_WAITING, PART_DONE, PART_WORKING, PART_WAITING, PART_DONE
    ]  # fmt: skip
    own = _part(9, section=IN_PROGRESS)
    row = replace(own, section=NEEDS_YOU, own=own, children=parts, held=ids, lead=asks)
    front = front_sections([row])
    want = [asks.card.work_id]
    assert [item.card.work_id for item in front.needs_you_works] == want  # the bell
    assert [r.card.work_id for r in work_tree.waiting_parts([row], own.card.work_id)] == want
    assert [m[1].work_id for m in work_view._needs_you_members(row, unfold=True)] == want
    assert "1 waits for you · 1 working · 2 waiting" == work_tree.progress(None, parts, ids)
    assert dict(work_chats._folder(row)[0]) == {
        PART_YOU: 1, PART_WORKING: 1, PART_WAITING: 2, PART_DONE: 2
    }  # fmt: skip
    lines = tuple(
        work_tree.tree_line(
            work_view.WorkRef.from_work_id(part.card.work_id),
            WORK,
            title="",
            state="open",
            row=part,
            href="#",
            held=ids,
        )
        for part in parts
    )
    assert [line.kind for line in lines] == kinds
    line = work_tree.EpicLine(None, lines, None)
    assert line.asks == "1 needs you"  # its Work page
    # Its list there (#6881): needs you, working, waiting, done.
    a, h, c, w, j, d = lines
    assert work_tree.EpicLine(None, (c, h, w, d, j, a), None).listed == (a, w, h, j, c, d)
    # No Work yet, or a ticket nobody started, comes after the waiting ones, then a parked
    # one (#7054); in each group the newest chat first, one with no time known last.
    def more(number, row):
        ref = work_view.WorkRef("o/r", number)
        return work_tree.tree_line(ref, WORK, title="", state="open", row=row, href="#", held=ids)

    status = replace(held.status, kind=work_story.NOT_STARTED)
    bare, ticket = more(7, None), more(2, replace(held, status=status))
    parked = more(8, shown(PARKED, parked_label=True)[1])
    dated = more(9, _part(9, section=IN_PROGRESS, status=replace(
        waits.status, kind=work_story.PARKED_WAIT)))
    mixed = (d, parked, bare, h, ticket, j, w, a)
    assert work_tree.EpicLine(None, (dated, *mixed), None).listed == (
        a, w, h, j, bare, ticket, dated, parked, d)
    now = datetime.now(UTC)
    aged = [replace(line, last=now - timedelta(hours=age)) for age, line in enumerate(mixed)]
    d, parked, _, h, ticket, j, w, a = aged
    got = work_tree.WorkTree(children=(bare, *aged[:2], *aged[3:])).line.listed
    assert got == (a, w, h, j, ticket, bare, parked, d)
    # The epic's own ask is counted once beside its part's.
    both = replace(row, own=replace(own, section=NEEDS_YOU))
    assert len(work_story.asking(both)) == 2
