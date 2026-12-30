"""A Work's date (#5766): before it the Work does not wait for the person, on it it asks again."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_work_hidden import (
    _client,
    _deck,
    _hide_rows,
    _ids,
    _later,
    _plain_hide,
)
from test_work_story import _work
from test_work_ui import NOW, WORK, _add, _app, _attention, _board, _closed, _insight
from test_work_unstarted import _backlog, _issue

from agentdeck import epic_branch, work_date
from agentdeck.chat_state import State, Why, Word
from agentdeck.db import Db
from agentdeck.web.work_view import SECTION_INPUTS, load_work_detail
from agentdeck.work import WorkRef
from agentdeck.work_date import WorkDate, parse_time, read_row, waiting_text
from agentdeck.work_overview import WorkAttention, WorkJob, work_href
from agentdeck.work_story import DONE, FINISHED, NEEDS_YOU, front_row, work_status

CHAT = "claude_code:test:worker"
PATH = f"/api/works/eerovil/agentdeck/{WORK.number}/date"


def _in(**gap) -> str:
    return (datetime.now(UTC) + timedelta(**gap)).isoformat()


def _put(client, until, *, path=PATH, sender=CHAT):
    return client.put(path, json={"until": until, "from": sender})


def _shift(db, until: datetime) -> None:
    """As if the day had come: the stored date's own time moved."""
    with db._conn:
        db._conn.execute("UPDATE work_hidden SET until = ?", (until.isoformat(),))


async def _refresh(app):
    await app.state.work_overview.refresh()
    return app.state.work_overview.overview


# --- the rule and the store ----------------------------------------------------------------------


def test_what_ends_a_date():
    until = datetime(2027, 1, 4, 7, 0, tzinfo=UTC)
    date = WorkDate("w", "2026-12-17T10:00:00+00:00", until, ("q1",), CHAT)

    def why(now, **changes):
        given = {"asked": frozenset({"q1"}), "finished": False, "chat_moved": None}
        return work_date.ended(date, now=now, **{**given, "turned": False, **changes})

    before, after = until - timedelta(days=1), until + timedelta(minutes=1)
    assert why(before) == "" and why(before, chat_moved=before) == ""
    assert why(before, asked=frozenset()) == ""  # answered, not new
    assert why(before, asked=frozenset({"q1", "q2"})) == "a new question"
    assert why(before, finished=True)
    # After its day the passed row stays until a turn that began after it: one that only ends
    # after the day says nothing of that, unless the deck saw it begin.
    later = until + timedelta(days=2)
    assert why(later) == "" and why(later, chat_moved=before) == ""
    assert why(later, chat_moved=after) == ""
    assert why(later, chat_moved=later) and why(after, chat_moved=after, turned=True)
    # As far ahead as a time goes, with a chat that moved.
    last = replace(date, until=datetime.max.replace(tzinfo=UTC))
    given = {"asked": frozenset(), "finished": False, "chat_moved": later, "turned": False}
    assert work_date.ended(last, now=later, **given) == ""


def test_damaged_stored_dates_count_as_due_with_no_known_questions():
    for until in ("soon", "2027-01-04T09:00:00", None):
        date = read_row("w", "2026-12-17T10:00:00+00:00", until, "nope")
        assert date.until is None and not date.ahead(NOW) and date.new_question({"q1"})
    assert read_row("w", "x", "2027-01-04T09:00:00+02:00", '{"a": 1}').questions == ()
    assert parse_time("2027-01-04T09:00:00+02:00") == datetime(2027, 1, 4, 7, tzinfo=UTC)


def test_a_date_this_host_cannot_show_is_no_date(monkeypatch):
    """The last hours of the year 9999, east of Greenwich: no page could draw them."""
    monkeypatch.setenv("TZ", "Europe/Helsinki")
    time.tzset()
    try:
        assert parse_time("9999-12-31T23:30:00+00:00") is None
        far = parse_time("9999-12-30T00:00:00+00:00")
        assert "9999" in waiting_text(far, datetime.now(UTC))
    finally:
        monkeypatch.undo()
        time.tzset()


def test_the_waiting_text_names_the_day_and_another_year():
    until = datetime(2027, 1, 4, 9, 0).astimezone()
    assert waiting_text(until, until - timedelta(hours=8)) == "Waiting until Mon 4 Jan 09:00"
    assert waiting_text(until, until - timedelta(days=9)) == "Waiting until Mon 4 Jan 2027 09:00"


def test_the_store_replaces_keeps_and_removes_only_the_date_it_was_asked_to(tmp_path):
    db = Db(tmp_path / "control.sqlite3")
    work, until = WORK.work_id, datetime(2027, 1, 4, 7, 0, tzinfo=UTC)

    first, replaced = db.set_work_date(work, until, ["q1"], CHAT)
    assert replaced is None and (first.until, first.questions, first.set_by) == (
        until,
        ("q1",),
        CHAT,
    )
    # A18: sent twice with a question asked in between, the first list stays.
    again, stood = db.set_work_date(work, until, ["q1", "q2"], CHAT)
    assert again == stood == first
    assert db.work_dates()[work].new_question({"q1", "q2"})
    # Another chat's, or one over Later's, is a date of its own, at the same moment too.
    other, replaced = db.set_work_date(work, until, ["q1", "q2"], "other:chat")
    assert replaced == first and db.work_date(work) == other
    assert (other.set_by, other.questions) == ("other:chat", ("q1", "q2"))
    assert db.put_off_work(work, until.isoformat(), ["q1"], other.written_at)
    assert db.work_date(work).set_by == ""
    first, replaced = db.set_work_date(work, until, ["q1"], CHAT)
    assert replaced.set_by == "" and db.work_date(work).set_by == CHAT
    # A12: a pass holding the old row removes only that one.
    moved, replaced = db.set_work_date(work, until + timedelta(days=1), [], CHAT)
    assert replaced == first
    assert db.clear_work_date(work, first.written_at) is None
    assert db.work_dates()[work] == moved
    assert db.clear_work_date(work) == moved and db.clear_work_date(work) is None
    # A16: a plain hide from before Hide went is no date, and removing a date leaves it.
    _plain_hide(db, work)
    assert db.work_dates() == {} and db.clear_work_date(work) is None
    assert _hide_rows(db) == [(work, None)]


# --- the status ----------------------------------------------------------------------------------


def _dated(*questions) -> WorkDate:
    return WorkDate("w", NOW.isoformat(), datetime.now(UTC) + timedelta(days=9), questions, CHAT)


ASK = WorkAttention(
    CHAT,
    "Worker chat",
    "waiting",
    "/chats/w",
    asks=True,
    question="Which?",
    question_ids=(f"{CHAT}:q1",),
)


def test_a_dated_work_waits_unless_it_moves_or_asks_something_new():
    """A5, A8: the date covers what waits for the person; work in progress shows as today."""

    def row(card, date=None):
        return front_row(replace(card, chat_key=CHAT, date=date), current=False)

    asked = replace(_work(), attention=(ASK,))
    known = ASK.question_ids
    waiting = row(asked, _dated(*known))
    assert waiting.section != NEEDS_YOU and waiting.parked
    assert waiting.line.startswith("Waiting until")
    # The same question, not asked when the date was set: it shows as today.
    assert row(asked, _dated()).section == row(asked).section == NEEDS_YOU
    moving = replace(_work(), working_count=1)
    today = work_status(moving)
    story = work_status(replace(moving, date=_dated()))
    # Only its known questions stay held.
    assert story == replace(today, asks_held=True)
    assert not row(moving, _dated()).parked
    # Another chat's turn shows over a question open since before the date, as does a closed
    # issue; the question itself stays held.
    busy = replace(_work(), chat_key=CHAT, date=_dated(*known), working_count=1)
    for card in (
        replace(busy, attention=(ASK,)),
        replace(busy, work_state="done", awaiting_finish=True),
    ):
        shown, story = front_row(card, current=False), work_status(card)
        assert shown.section not in {NEEDS_YOU, FINISHED} and not shown.parked
        assert (story.headline, story.asks_held) == ("Working", True)
        assert front_row(replace(card, working_count=0), current=False).parked
    closed = replace(busy, work_state="done", awaiting_finish=True)
    assert work_status(closed).detail.startswith("When it finishes: Waiting until")


def test_a_background_wake_alone_leaves_a_dated_work_waiting():
    """A8: its own notification opened the turn, so nobody answered what it waits on (#2760)."""

    def status(card, **changes):
        woken = replace(card, working_count=1, date=_dated(), **changes)
        return work_status(woken), front_row(woken, current=True)

    stopped = _work()
    for card in (stopped, replace(stopped, work_state="done", awaiting_finish=True)):
        story, row = status(card, woke_itself=True)
        assert story.asks_held and row.parked and row.section != NEEDS_YOU
    assert not status(stopped, woke_itself=False)[1].parked  # a turn a message opened
    queued = WorkJob("queued", "tests", NOW)
    _story, row = status(stopped, woke_itself=True, jobs=(queued,))
    assert not row.parked  # the job under it moves by itself


# --- through the deck ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stopped_work_waits_until_its_day_and_is_new_again_on_it(tmp_path, monkeypatch):
    """A1, A2, A6, A7, A9: set by an agent, held over a comment, asked again on the day."""
    app, record = _deck(tmp_path, monkeypatch)
    db, client = app.state.control_db, _client(app)
    assert _ids((await app.state.work_overview.current()).front.needs_you) == [WORK.work_id]
    assert client.get(PATH).json() == {"work_id": WORK.work_id, "date": None}

    until = datetime.now(UTC) + timedelta(days=18)
    answer = _put(client, until.isoformat())
    assert answer.status_code == 200, answer.text
    assert parse_time(answer.json()["date"]["until"]) == until
    assert answer.json()["date"]["set_by"] == CHAT and answer.json()["replaced"] is None
    overview = app.state.work_overview.overview
    assert _ids(overview.front.parked) == [WORK.work_id] and overview.front.needs_you == ()
    assert overview.next_date == until
    assert client.get("/api/works/needs-you").json().get("works", []) == []
    page = client.get(work_href(WORK.work_id)).text
    assert "Waiting until" in page and "Date set by <a" in page and ">worker</a>" in page
    assert "/date" not in page  # the owner gets no control for it

    moved = until + timedelta(days=1)
    changed = _put(client, moved.isoformat()).json()
    assert parse_time(changed["replaced"]["until"]) == until
    assert parse_time(client.get(PATH).json()["date"]["until"]) == moved
    record["updatedAt"] = "2026-12-17T10:00:00Z"  # what a new comment moves
    assert _ids((await _refresh(app)).front.parked) == [WORK.work_id]

    due = datetime.now(UTC) - timedelta(seconds=1)
    _shift(db, due)
    (row,) = (await _refresh(app)).front.needs_you
    assert row.unseen and row.stopped_at >= due
    client.get(work_href(WORK.work_id))
    (again,) = (await _refresh(app)).front.needs_you
    assert again.stopped_at == row.stopped_at and not again.unseen
    assert db.work_dates()[WORK.work_id].until == due
    # The chat rested since the day came, so its next short turn began after it.
    await _chat(app, last_activity=datetime.now(UTC) + timedelta(hours=1))
    assert db.work_dates() == {}


async def _chat(app, **changes):
    """The chat as changed, and a pass that saw it."""
    state = app.state.app_state
    state.update_session(replace(state.sessions[CHAT], **changes))
    getattr(app.state, "work_card_cache", {}).clear()
    return await _refresh(app)


@pytest.mark.asyncio
async def test_a_passed_date_goes_once_a_turn_begins_after_it(tmp_path, monkeypatch):
    """A9: the turn that ran over the moment keeps it, whatever it still writes."""
    app, _record = _deck(tmp_path, monkeypatch)
    db, day = app.state.control_db, datetime.now(UTC) - timedelta(minutes=1)
    for begins in ({"thinking": True}, {"last_activity": datetime.now(UTC)}):
        db.set_work_date(WORK.work_id, day, [], CHAT)
        await _chat(app, thinking=True)
        await _chat(app, thinking=False, last_activity=datetime.now(UTC))
        assert db.work_date(WORK.work_id) is not None
        # A restarted web process notes the rest anew.
        app.state.work_date_rests = {}
        await _chat(app)
        assert db.work_date(WORK.work_id) is not None
        begins = {
            key: value if key == "thinking" else datetime.now(UTC) for key, value in begins.items()
        }
        await _chat(app, **begins)
        assert db.work_dates() == {}, begins


@pytest.mark.asyncio
async def test_a_core_that_was_silent_for_a_while_ends_no_date(tmp_path, monkeypatch):
    """#6869: the turn that ran over the moment is the same one when the deck sees it again."""
    app, _record = _deck(tmp_path, monkeypatch)
    db, day = app.state.control_db, datetime.now(UTC) - timedelta(minutes=1)
    db.set_work_date(WORK.work_id, day, [], CHAT)
    works = State(Word.WORKING, Why.TURN, CHAT, turn_open=True)
    silent = State(Word.NOT_KNOWN, Why.NO_CORE, CHAT, confirmed=False)
    for state in (works, silent, works):
        app.state.app_state.told_for_pages = lambda *_, state=state: lambda session: state
        app.state.app_state.sessions_changed()
        await _chat(app)
        assert db.work_date(WORK.work_id) is not None, state.word


@pytest.mark.asyncio
async def test_an_agent_takes_a_date_off(tmp_path, monkeypatch):
    """A7."""
    app, _record = _deck(tmp_path, monkeypatch)
    client, until = _client(app), datetime.now(UTC) + timedelta(days=2)
    await app.state.work_overview.current()
    _put(client, until.isoformat())
    removed = client.delete(PATH).json()
    assert parse_time(removed["removed"]["until"]) == until and removed["date"] is None
    assert _ids(app.state.work_overview.overview.front.needs_you) == [WORK.work_id]
    assert client.delete(PATH).json()["removed"] is None


@pytest.mark.asyncio
async def test_an_old_issue_no_agent_started_is_listed_while_it_waits_and_on_the_day(tmp_path):
    """A3: past the fourteen-day window, by its date alone."""
    app = _app(tmp_path)
    _add(app, CHAT)
    backlog = _backlog(_issue(WORK.number, age=timedelta(days=20)))
    app.state.issues.read_board = lambda: backlog.board
    app.state.issues.cached = lambda: backlog
    app.state.issues.cached_issues = lambda refs: {
        ref: {"title": "Old", "state": "open", "is_pr": False} for ref in refs if ref[1] == 2147
    }
    assert (await app.state.work_overview.current()).cards == ()

    client = _client(app)
    answer = _put(client, _in(days=18))
    assert answer.status_code == 200, answer.text
    front = app.state.work_overview.overview.front
    assert _ids(front.parked) == [WORK.work_id] and front.needs_you == ()
    _shift(app.state.control_db, datetime.now(UTC) - timedelta(seconds=1))
    (row,) = (await _refresh(app)).front.needs_you
    assert row.status.headline == "Not started" and row.unseen


@pytest.mark.asyncio
async def test_a_work_whose_chat_is_long_quiet_still_asks_on_its_day(tmp_path, monkeypatch):
    """A4."""
    app, _record = _deck(tmp_path, monkeypatch)
    state = app.state.app_state
    state.update_session(replace(state.sessions[CHAT], last_activity=NOW - timedelta(days=30)))
    other = WorkRef("eerovil/agentdeck", 5000)
    _add(app, "claude_code:test:other", other, last_activity=NOW - timedelta(days=30))
    db = app.state.control_db
    db.set_work_date(other.work_id, datetime.now(UTC) + timedelta(days=1), [], CHAT)
    overview = await _refresh(app)
    assert other.work_id in {card.work_id for card in overview.cards}
    _shift(db, datetime.now(UTC) - timedelta(seconds=1))
    overview = await _refresh(app)
    assert other.work_id in {card.work_id for card in overview.cards}
    assert other.work_id in db.work_dates()


@pytest.mark.asyncio
async def test_a_new_question_ends_the_date_also_while_a_turn_runs(tmp_path, monkeypatch):
    """A5: the question open when the date was set holds it; another one ends it."""
    import agentdeck.providers as providers
    from agentdeck.models import InteractionQuestion, PendingInteraction

    app, _record = _deck(tmp_path, monkeypatch)
    _attention(app, _insight(CHAT, "stalled"))
    live = {"id": "q1"}

    def box(session, accounts):
        if session.key != CHAT:
            return None
        asked = (InteractionQuestion(live["id"], "", "Which?"),)
        return PendingInteraction(live["id"], "question", "t", None, "Pick", questions=asked)

    monkeypatch.setattr(providers, "pending_interaction_for", box)
    client, db = _client(app), app.state.control_db
    await app.state.work_overview.current()
    assert _put(client, _in(days=3)).status_code == 200
    known = db.work_dates()[WORK.work_id].questions
    assert any(item.endswith("q1") for item in known), known
    assert _ids(app.state.work_overview.overview.front.needs_you) == []
    # The page asks nothing either; with the date off it asks again, in an open page too.
    href = work_href(WORK.work_id)
    page = client.get(href).text
    assert "Waiting until" in page
    assert "data-wd-questions" not in page and "data-wd-attention=" not in page
    detail = await load_work_detail(app, WORK)
    undated = replace(detail, card=replace(detail.card, date=None))
    read = SECTION_INPUTS["questions"]
    assert read(detail, detail.status) != read(undated, undated.status)
    # Nor while another chat works before the day.
    busy = "claude_code:test:busy"
    _add(app, busy, WORK, thinking=True)
    getattr(app.state, "work_card_cache", {}).clear()
    await _refresh(app)
    page = client.get(href).text
    assert "When it finishes: Waiting until" in page and "data-wd-you" in page
    assert "data-wd-questions" not in page and "data-wd-attention=" not in page
    state = app.state.app_state
    state.update_session(replace(state.sessions[busy], thinking=False))
    getattr(app.state, "work_card_cache", {}).clear()
    await _refresh(app)
    client.delete(PATH)
    page = client.get(href).text
    assert "data-wd-questions" in page and "data-wd-attention=" in page
    assert _put(client, _in(days=3)).status_code == 200

    live["id"] = "q2"
    # It asks at once, also while the dates cannot be read; the next readable pass removes it.
    with monkeypatch.context() as patch:
        patch.setattr(db, "work_dates", _unreadable)
        getattr(app.state, "work_card_cache", {}).clear()
        assert _ids((await _refresh(app)).front.needs_you) == [WORK.work_id]
    assert db.work_date(WORK.work_id) is not None
    state = app.state.app_state
    state.update_session(replace(state.sessions[CHAT], thinking=True))
    getattr(app.state, "work_card_cache", {}).clear()
    await _refresh(app)
    assert db.work_dates() == {}
    state.update_session(replace(state.sessions[CHAT], thinking=False))
    assert _ids((await _refresh(app)).front.needs_you) == [WORK.work_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck", [False, True], ids=["ends", "date-write-fails"])
async def test_a_work_closed_before_its_day_waits_with_finish_and_finish_ends_it(
    tmp_path, monkeypatch, stuck
):
    """A10. The Finish stands when the date cannot be removed with it; the next pass does."""
    app = _app(tmp_path, board=_board())
    _add(app, CHAT, WORK)
    db, client = app.state.control_db, _client(app)
    await _refresh(app)  # only a close after the deck's first pass waits for Finish
    db.set_work_date(WORK.work_id, datetime.now(UTC) + timedelta(days=5), [], CHAT)
    _closed(app, {WORK.number: datetime.now(UTC)})
    overview = await _refresh(app)
    (card,) = overview.cards
    assert card.awaiting_finish and _ids(overview.front.parked) == [WORK.work_id]
    assert overview.front.needs_you == ()
    assert 'value="finish"' in client.get(work_href(WORK.work_id)).text

    def failing(*_args):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        if stuck:
            patch.setattr(db, "clear_work_date", failing)
        pressed = client.post(
            work_href(WORK.work_id) + "/visibility",
            data={"action": "finish", "client_action_id": "finish-1"},
        )
        assert bool(db.work_dates()) is stuck
    assert pressed.status_code == 200 and 'data-wd-receipt="sent"' in pressed.text, pressed.text
    await _refresh(app)
    assert db.work_dates() == {}
    assert work_status(app.state.work_overview.overview.cards[0]).tone == DONE


@pytest.mark.asyncio
async def test_a_date_of_no_open_work_is_refused(tmp_path, monkeypatch):
    """A11."""
    app, _record = _deck(tmp_path, monkeypatch)
    client, db = _client(app), app.state.control_db
    await app.state.work_overview.current()
    day = _in(days=3)
    assert _put(client, _in(minutes=-1)).status_code == 422
    assert _put(client, "2027-01-04T09:00:00").status_code == 422
    assert _put(client, "tomorrow").status_code == 422
    assert _put(client, day, sender="nobody:at:all").status_code == 404
    lookup = app.state.issues.cached_issues
    app.state.issues.cached_issues = lambda refs: {
        key: value for key, value in lookup(refs).items() if key in refs
    }
    # Only GitHub's own answer makes an issue missing; a read that fails says nothing of it.
    path, answers = "/api/works/eerovil/agentdeck/999999/date", []

    async def gh(args, repository):
        answers.append(args)
        return 1, b"", b"gh: Not Found (HTTP 404)" if len(answers) > 1 else b"timed out"

    monkeypatch.setattr(epic_branch, "call_gh", gh)
    assert _put(client, day, path=path).status_code == 503
    unknown = _put(client, day, path=path)
    assert unknown.status_code == 404, unknown.text
    _closed(app, {77: NOW - timedelta(days=90)})
    finished = _put(client, day, path="/api/works/eerovil/agentdeck/77/date")
    assert finished.status_code == 409, finished.text
    assert db.work_dates() == {}


def _unreadable(*args, **kwargs):
    raise sqlite3.OperationalError("disk I/O error")


@pytest.mark.asyncio
async def test_a_date_the_deck_cannot_check_or_store_is_refused(tmp_path, monkeypatch):
    """A11: a pass that did not read everything may miss a question, so it decides nothing."""
    from agentdeck.web import work_view

    app, _record = _deck(tmp_path, monkeypatch)
    client, db = _client(app), app.state.control_db
    await app.state.work_overview.current()
    with monkeypatch.context() as patch:
        patch.setattr(db, "set_work_date", _unreadable)
        assert _put(client, _in(days=3)).status_code == 503
    read = work_view._work_dates

    def degraded(app):
        work_view._degraded("work_dates")
        return read(app)

    with monkeypatch.context() as patch:
        patch.setattr(work_view, "_work_dates", degraded)
        assert _put(client, _in(days=3)).status_code == 503
    # An issue the front page does not list is read on its own, and that read is checked too.
    path, lookup = "/api/works/eerovil/agentdeck/4100/date", app.state.issues.cached_issues
    record = {"title": "Old", "state": "open", "is_pr": False}
    broken = {"cached": False, "degraded": False}

    def cached(refs):
        one = {ref[1] for ref in refs} == {4100}
        if one and broken["cached"]:
            raise sqlite3.OperationalError("disk I/O error")
        if one and broken["degraded"]:
            work_view._degraded("work_dates")
        return {**lookup(refs), **{ref: record for ref in refs if ref[1] == 4100}}

    monkeypatch.setattr(app.state.issues, "cached_issues", cached)
    for name in broken:
        broken[name] = True
        assert _put(client, _in(days=3), path=path).status_code == 503, name
        broken[name] = False
    # Nor does a half-read pass say the issue does not exist.
    record_held, absent = dict(record), []

    async def missing(repository, number):
        absent.append(number)

    with monkeypatch.context() as patch:
        patch.setattr("agentdeck.epic_preview.read_issue", missing)
        record.clear()
        broken["degraded"] = True
        assert _put(client, _in(days=3), path=path).status_code == 503
        broken["degraded"] = False
        assert _put(client, _in(days=3), path=path).status_code == 404
        assert absent == [4100, 4100]
        record.update(record_held)
    assert db.work_dates() == {}
    assert _put(client, _in(days=3), path=path).status_code == 200


@pytest.mark.asyncio
async def test_an_issue_the_deck_holds_no_record_of_gets_a_date(tmp_path, monkeypatch):
    """Its first read failed, which holds the next one back for a minute; GitHub answers now."""
    from agentdeck.issue_context import IssueResolver
    from agentdeck.kanban import KanbanTitleCache

    app, _record = _deck(tmp_path, monkeypatch)
    client = _client(app)
    await app.state.work_overview.current()
    monkeypatch.setattr("agentdeck.kanban.shutil.which", lambda name: "/usr/bin/gh")
    resolver = IssueResolver(poller_root=tmp_path / "poller", cache_path=tmp_path / "gh.db")
    known, reads = app.state.issues.cached_issues, []

    async def fetch(self, ref):
        reads.append(ref.number)
        record = {"title": "Old", "state": "open", "is_pr": False}
        return ref, record if len(reads) > 1 else None

    async def gh(args, repository):
        return 0, b'{"state": "open", "labels": [], "pull": false}', b""

    def cached(refs):
        own = [ref for ref in refs if ref[1] == 4100]
        held = {ref: row for ref, row in known(refs).items() if ref in refs and ref not in own}
        return {**held, **resolver.cached_issues(own)}

    monkeypatch.setattr(KanbanTitleCache, "_fetch", fetch)
    monkeypatch.setattr(epic_branch, "call_gh", gh)
    issues = app.state.issues
    monkeypatch.setattr(issues, "cached_issues", cached)
    for name in ("refresh_stale_issue_records", "refresh_issue_records"):
        monkeypatch.setattr(issues, name, getattr(resolver, name), raising=False)
    path = "/api/works/eerovil/agentdeck/4100/date"
    answer = _put(client, _in(days=3), path=path)
    assert answer.status_code == 200, answer.text
    assert reads == [4100, 4100]
    # Listed for its date alone, it has a page too, with no kept pass to draw it from (#6909).
    assert await load_work_detail(app, WorkRef("eerovil/agentdeck", 4100))


@pytest.mark.asyncio
async def test_unreadable_dates_keep_the_last_ones_and_none_known_keeps_the_last_page(
    tmp_path, monkeypatch
):
    """A13: also when the day comes while they cannot be read, on the list and the page."""
    app, _record = _deck(tmp_path, monkeypatch)
    client, db = _client(app), app.state.control_db
    await app.state.work_overview.current()
    assert _put(client, _in(days=3)).status_code == 200
    dates, _read_at = app.state.work_dates_read
    due = datetime.now(UTC) - timedelta(days=2)
    passed = {key: replace(date, until=due) for key, date in dates.items()}
    state = app.state.app_state
    state.update_session(replace(state.sessions[CHAT], last_activity=datetime.now(UTC)))
    with monkeypatch.context() as patch:
        patch.setattr(db, "work_dates", _unreadable)
        app.state.work_dates_read = (passed, due - timedelta(hours=1))
        overview = await _refresh(app)
        assert _ids(overview.front.parked) == [WORK.work_id]
        assert "work_dates" in overview.degraded
        assert datetime.now(UTC) < overview.next_date < datetime.now(UTC) + timedelta(minutes=2)
        assert "Waiting until" in client.get(work_href(WORK.work_id)).text
    assert db.work_date(WORK.work_id) is not None
    _shift(db, due)
    assert _ids((await _refresh(app)).front.needs_you) == [WORK.work_id]
    monkeypatch.setattr(db, "work_dates", _unreadable)
    overview = app.state.work_overview.overview
    app.state.work_dates_read = None
    with pytest.raises(sqlite3.Error):
        await _refresh(app)
    assert app.state.work_overview.overview is overview


@pytest.mark.asyncio
async def test_later_takes_an_agents_date_over(tmp_path, monkeypatch):
    """A14, A20."""
    app, _record = _deck(tmp_path, monkeypatch)
    client, db = _client(app), app.state.control_db
    await app.state.work_overview.current()
    _put(client, _in(days=3))
    _shift(db, datetime.now(UTC) - timedelta(seconds=1))
    await _refresh(app)
    assert "data-work-date-by" not in client.get(work_href(WORK.work_id)).text
    seen = db.work_dates()[WORK.work_id].written_at
    asked = json.dumps([])
    assert _later(client, asked=asked, seen=seen, action_id="day").status_code == 200
    assert db.work_dates()[WORK.work_id].set_by == ""
    page = client.get(work_href(WORK.work_id)).text
    assert "Waiting until" in page and "data-work-date-by" not in page


def test_the_page_names_no_chat_the_deck_does_not_have():
    from agentdeck.web.work_view import _date_by

    state = SimpleNamespace(sessions={}, chat_path_for_session=lambda key: f"/sessions/{key}")
    assert _date_by(state, _dated()) == (f"/sessions/{CHAT}", "a chat")
    assert _date_by(state, None) is None
    assert _date_by(state, replace(_dated(), set_by="")) is None
