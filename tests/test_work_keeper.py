"""The Work keeper (#4865, #5092): the hourly wake's store fences, its sweep and delivery
check, and what an epic's own chat hears of its parts."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck import work_keeper, work_router
from agentdeck.db import Db
from agentdeck.models import BACKGROUND_TASK_ACTIVITY
from agentdeck.providers.instructions import EPIC_RESEARCH
from agentdeck.scheduled_messages import ScheduledMessage, ScheduledMessageService
from agentdeck.work import WorkRef
from agentdeck.work_keeper_store import RUNNING, STOPPED

PARENT = WorkRef("owner/repo", 10)
CHAT = "claude_code:main:chat"


@pytest.fixture
def db(tmp_path):
    store = Db(tmp_path / "deck.db", 30)
    yield store
    store.close()


def _wake(keeper, at, chat=CHAT):
    return ScheduledMessage(
        id=work_keeper.wake_id(keeper, chat, at),
        chat_id=chat,
        text="wake",
        due_at=at,
        created_at=at,
    )


def _state(db, rows):
    return {row.id: row.state for row in rows}


def _rows(db, chat=CHAT):
    return db._conn.execute(
        "SELECT id, state FROM scheduled_messages WHERE chat_id = ? ORDER BY id", (chat,)
    ).fetchall()


def test_one_wake_waits_at_a_time_and_stop_cancels_it_unsent(db):
    """Notes (a) of the design review: at most one unsent wake per Work; a row in delivery
    keeps its id; a known failure or a cancel lets a later hour wake again."""
    assert db.keeper_on(PARENT.work_id, CHAT)
    assert not db.keeper_on(PARENT.work_id, CHAT), "already on"
    keeper = db.keeper(PARENT.work_id)
    assert keeper.state == RUNNING
    now = datetime(2026, 12, 4, 10, 5, tzinfo=UTC)
    first = _wake(keeper, now)
    assert db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, first)
    # A later hour waits while the first is unsent, and while it is in delivery.
    later = _wake(keeper, now + timedelta(hours=1))
    assert not db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, later)
    assert db.claim_scheduled_message(first.id)
    assert not db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, later)
    # Stop leaves a claimed row to its delivery; a failed one lets the next hour wake.
    db.settle_scheduled_message(first.id, "failed", "down")
    assert db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, later)
    # Stop cancels the unsent wake in its own transaction; nothing is stored after it.
    assert db.keeper_off(PARENT.work_id)
    assert not db.keeper_off(PARENT.work_id)
    assert db.keeper(PARENT.work_id).state == STOPPED
    assert dict(_rows(db)) == {first.id: "cancelled", later.id: "cancelled"}
    third = _wake(keeper, now + timedelta(hours=2))
    assert not db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, third)
    # A new on period names a new period: the old one's wake is refused.
    assert db.keeper_on(PARENT.work_id, CHAT)
    again = db.keeper(PARENT.work_id)
    assert again.started_at != keeper.started_at
    assert not db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, third)
    fresh = _wake(again, now + timedelta(hours=2))
    assert fresh.id != third.id
    assert db.schedule_keeper_wake(PARENT.work_id, again.started_at, fresh)
    # Another Work's wakes are its own.
    other = "github_issue:owner/repo#1"
    assert db.keeper_on(other, CHAT)
    assert db.keeper_off(other)
    assert dict(_rows(db))[fresh.id] == "scheduled"


def _stop_from_another_process(db, during):
    """While ``db`` runs ``during``, try Stop's write from another connection the moment
    ``db`` reads the keeper row: True when that write had to wait (it was fenced)."""
    other = sqlite3.connect(str(db.path), timeout=0)
    fenced = []

    def at(statement):
        if "FROM work_keepers WHERE work_id" in statement and not fenced:
            try:
                with other:
                    other.execute("UPDATE work_keepers SET state = ?", (STOPPED,))
                fenced.append(False)
            except sqlite3.OperationalError:
                fenced.append(True)

    db._conn.set_trace_callback(at)
    try:
        result = during()
    finally:
        db._conn.set_trace_callback(None)
        other.close()
    return fenced == [True], result


def test_stop_start_and_a_wake_are_fenced_against_another_process(db):
    """Review of a31a912d: the keeper's read-then-write runs under SQLite's write lock, so
    another process's Stop or Start waits for it, and a claim never undoes a cancel."""
    assert db.keeper_on(PARENT.work_id, CHAT)
    keeper = db.keeper(PARENT.work_id)
    now = datetime(2026, 12, 4, 10, 5, tzinfo=UTC)
    first = _wake(keeper, now)
    fenced, stored = _stop_from_another_process(
        db, lambda: db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, first)
    )
    assert fenced and stored
    assert db.keeper_off(PARENT.work_id)
    fenced, started = _stop_from_another_process(db, lambda: db.keeper_on(PARENT.work_id, CHAT))
    assert fenced and started
    # Two processes on one file: one Start wins, one wake waits; Stop then cancels it,
    # and the other process's claim can no longer take it.
    second = Db(db.path, 30)
    try:
        assert not second.keeper_on(PARENT.work_id, CHAT)
        again = second.keeper(PARENT.work_id)
        wake = _wake(again, now + timedelta(hours=1))
        assert db.schedule_keeper_wake(PARENT.work_id, again.started_at, wake)
        other_hour = _wake(again, now + timedelta(hours=2), chat="claude_code:main:other")
        assert not second.schedule_keeper_wake(PARENT.work_id, again.started_at, other_hour)
        assert second.keeper_off(PARENT.work_id)
        assert not db.claim_scheduled_message(wake.id)
        assert dict(_rows(db))[wake.id] == "cancelled"
        # A row already in delivery is still retried under its own id.
        assert db.keeper_on(PARENT.work_id, CHAT)
        third = db.keeper(PARENT.work_id)
        sent = _wake(third, now + timedelta(hours=3))
        assert second.schedule_keeper_wake(PARENT.work_id, third.started_at, sent)
        assert db.claim_scheduled_message(sent.id)
        assert second.claim_scheduled_message(sent.id)
    finally:
        second.close()


def test_a_failed_commit_leaves_no_write_open_for_a_later_one(db):
    """Review of acaae2ad: a commit that fails rolls back, so the next unrelated write
    neither fails on an open transaction nor commits the failed Start with it."""
    conn = db._conn
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("CREATE TABLE refs (id INTEGER PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE pins (ref INTEGER REFERENCES refs(id) DEFERRABLE INITIALLY DEFERRED)"
    )
    conn.commit()
    # A deferred foreign key fails only at COMMIT: the commit of this Start fails.
    conn.execute(
        "CREATE TEMP TRIGGER late AFTER INSERT ON work_keepers"
        " BEGIN INSERT INTO pins VALUES (99); END"
    )
    with pytest.raises(sqlite3.Error):
        db.keeper_on(PARENT.work_id, CHAT)
    conn.execute("DROP TRIGGER late")
    assert not conn.in_transaction
    assert db.keeper(PARENT.work_id) is None
    assert db.keeper_on("github_issue:owner/repo#1", CHAT)
    assert db.keeper(PARENT.work_id) is None
    assert db.keeper_on(PARENT.work_id, CHAT)


def test_the_cut_over_runs_an_old_start_and_cancels_the_old_modes_messages(db):
    assert db.keeper_on(PARENT.work_id, CHAT)
    db._conn.execute("UPDATE work_keepers SET state = 'starting'")
    for message_id in ("keeper:event:d1:owner/repo#11", "keeper-stopped:x", "other:1"):
        stamp = datetime.now(UTC)
        assert db.record_scheduled_message(
            ScheduledMessage(id=message_id, chat_id=CHAT, text="t", due_at=stamp, created_at=stamp)
        )
    assert db.keeper_cut_over()
    assert db.keeper(PARENT.work_id).state == RUNNING
    assert dict(_rows(db)) == {
        "keeper-stopped:x": "cancelled",
        "keeper:event:d1:owner/repo#11": "cancelled",
        "other:1": "scheduled",
    }


class _AppState:
    def __init__(self, legs):
        self.legs = legs  # chat id -> its current leg
        self.helpers: set = set()  # keys of legs a helper agent keeps working
        self.presentations = 0

    def session_presentation(self):
        self.presentations += 1
        helpers = set(self.helpers)
        return SimpleNamespace(has_working_subagent=lambda session: session.key in helpers)

    def work_projection(self):
        return None

    def chat_by_id(self, chat_id):
        return chat_id if chat_id in self.legs else None

    def current_session_for_chat(self, chat):
        return self.legs.get(chat)

    @property
    def sessions(self):
        return self.legs


class _Messages:
    def __init__(self, db):
        self.db = db
        self.noted = 0
        self.scheduled: list = []

    def visible(self, chat_id):
        return self.db.load_visible_scheduled_messages(chat_id)

    def exists(self, message_id):
        return self.db.has_scheduled_message(message_id)

    def schedule(self, message):
        self.scheduled.append(message)
        return self.db.record_scheduled_message(message)

    def note_stored(self):
        self.noted += 1


def _leg(quiet=timedelta(hours=2), **changes):
    fields = {
        "key": CHAT,
        "thinking": False,
        "activity": None,
        "question": None,
        "owned_role": "work",
        "last_message_at": datetime.now(UTC) - quiet,
    }
    return SimpleNamespace(**{**fields, **changes})


def _sweep_app(db, monkeypatch, leg, owners=None, closed=()):
    owners = {PARENT.work_id: CHAT} if owners is None else owners
    monkeypatch.setattr(
        work_router,
        "owner_of_issue",
        lambda state, repo, number, projection=None: (
            (owners[f"github_issue:{repo}#{number}"], "")
            if f"github_issue:{repo}#{number}" in owners
            else None
        ),
    )
    issues = SimpleNamespace(
        cached_issues=lambda keys: {
            key: {"state": "closed" if key in closed else "open"} for key in keys
        }
    )
    return SimpleNamespace(
        state=SimpleNamespace(
            db=db,
            app_state=_AppState({CHAT: leg}),
            issues=issues,
            scheduled_messages=_Messages(db),
        )
    )


def test_the_sweep_wakes_a_quiet_epic_once_and_only_while_on(db, monkeypatch):
    app = _sweep_app(db, monkeypatch, _leg())
    service = work_keeper.KeeperService(app)
    service.sweep()
    assert _rows(db) == [], "off: no wake"
    assert db.keeper_on(PARENT.work_id, CHAT)
    service.sweep()
    [(wake, state)] = _rows(db)
    assert wake.startswith(f"keeper-wake:{PARENT.work_id}:") and state == "scheduled"
    assert app.state.scheduled_messages.noted == 1
    message = db.load_scheduled_message(wake)
    assert "/api/works/owner/repo/10/keeper/steps" in message.text
    assert "`parts_read` or `parts_fresh` is false, read them live first" in message.text
    assert EPIC_RESEARCH in message.text
    assert "GET $AGENTDECK_URL/api/guide/epics" in message.text
    assert "Close the epic only once its goal is met live" in message.text
    # A sweep an hour on while it waits stores nothing new.
    service.sweep(datetime.now(UTC) + timedelta(hours=1))
    assert len(_rows(db)) == 1
    # Busy, asking, or spoken to within the hour: no wake, after the first went out.
    db.claim_scheduled_message(wake)
    db.settle_scheduled_message(wake, "delivered")
    # A chat whose label names only a background command, while a helper agent it started
    # still works (review of #5093): busy too, as the Work overview reads it.
    background = _leg(thinking=True, activity=BACKGROUND_TASK_ACTIVITY)
    app.state.app_state.helpers.add(CHAT)
    for leg in (
        _leg(thinking=True),
        _leg(question="Which?"),
        _leg(quiet=timedelta(minutes=-90)),  # 30 minutes before that sweep
        background,
    ):
        app.state.app_state.legs[CHAT] = leg
        service.sweep(datetime.now(UTC) + timedelta(hours=2))
    assert len(_rows(db)) == 1
    # Only that chat's sweep read the presentation; with the helper done it is quiet.
    assert app.state.app_state.presentations == 1
    app.state.app_state.helpers.clear()
    service.sweep(datetime.now(UTC) + timedelta(hours=2))
    assert len(_rows(db)) == 2
    db.claim_scheduled_message(_rows(db)[-1][0])
    db.settle_scheduled_message(_rows(db)[-1][0], "delivered")
    # A presentation that cannot be read is not quiet.
    app.state.app_state.session_presentation = lambda: 1 / 0
    service.sweep(datetime.now(UTC) + timedelta(hours=4))
    assert len(_rows(db)) == 2
    app.state.app_state.legs[CHAT] = _leg()
    service.sweep(datetime.now(UTC) + timedelta(hours=4))
    assert len(_rows(db)) == 3


def test_a_failed_cut_over_is_tried_again_and_its_old_messages_never_go(db, monkeypatch):
    """Review of #5093: one failed write counted as done, leaving the old mode's queued
    messages to go and its starting row unchanged until the next restart."""
    app = _sweep_app(db, monkeypatch, _leg())
    assert db.keeper_on(PARENT.work_id, CHAT)
    db._conn.execute("UPDATE work_keepers SET state = 'starting'")
    stamp = datetime.now(UTC)
    old = ScheduledMessage(
        id="keeper:event:d1:x", chat_id=CHAT, text="t", due_at=stamp, created_at=stamp
    )
    assert db.record_scheduled_message(old)
    db._conn.execute(
        "CREATE TEMP TRIGGER down BEFORE UPDATE ON work_keepers BEGIN SELECT RAISE(ABORT, 'down');"
        " END"
    )
    service = work_keeper.KeeperService(app)
    service.sweep()
    assert not service._cut_over
    assert dict(_rows(db)) == {old.id: "scheduled"}
    # Meanwhile the old mode's message is refused just before its claim.
    assert not work_keeper.wake_wanted(app, old, _leg())
    db._conn.execute("DROP TRIGGER down")
    service.sweep()
    assert service._cut_over and db.keeper(PARENT.work_id).state == RUNNING
    assert dict(_rows(db))[old.id] == "cancelled"


def test_an_unread_epic_keeps_its_wake_on_and_wakes_nobody(db, monkeypatch):
    """Review of #5093: an unread or failing issue cache read as open, and a wake stored
    before its epic closed still went. Unknown skips the sweep and stops the send; only a
    known close turns the wake off."""
    leg = _leg()
    app = _sweep_app(db, monkeypatch, leg)
    assert db.keeper_on(PARENT.work_id, CHAT)
    records: dict = {}
    cache = SimpleNamespace(
        cached_issues=lambda refs: {ref: records[ref] for ref in refs if ref in records}
    )
    service = work_keeper.KeeperService(app)
    for issues in (cache, SimpleNamespace(cached_issues=lambda refs: 1 / 0)):
        app.state.issues = issues
        service.sweep()
        assert _rows(db) == [] and db.keeper(PARENT.work_id).state == RUNNING
    # Read open again: the next sweep wakes the chat.
    app.state.issues = cache
    records[(PARENT.repository, PARENT.number)] = {"state": "OPEN"}
    service.sweep()
    [(wake, _)] = _rows(db)
    message = db.load_scheduled_message(wake)
    assert work_keeper.wake_wanted(app, message, leg)
    # Closed or unread after it was stored and before its claim: not sent.
    records[(PARENT.repository, PARENT.number)] = {"state": "CLOSED"}
    assert not work_keeper.wake_wanted(app, message, leg)
    del records[(PARENT.repository, PARENT.number)]
    assert not work_keeper.wake_wanted(app, message, leg)
    # A known close turns the wake off at the next sweep.
    records[(PARENT.repository, PARENT.number)] = {"state": "closed"}
    service.sweep()
    assert db.keeper(PARENT.work_id).state == STOPPED


def test_a_closed_epic_turns_its_wake_off_and_an_old_keeper_leg_is_told_once(
    db, monkeypatch, caplog
):
    app = _sweep_app(db, monkeypatch, _leg(owned_role="keeper"), closed=[("owner/repo", 10)])
    assert db.keeper_on(PARENT.work_id, CHAT)
    service = work_keeper.KeeperService(app)
    # A failed Stop leaves it on and says so; the sweep goes on, and the next one stops it.
    db._conn.execute(
        "CREATE TEMP TRIGGER refuse BEFORE UPDATE ON work_keepers"
        " BEGIN SELECT RAISE(ABORT, 'disk'); END"
    )
    with caplog.at_level(logging.INFO, logger="agentdeck.work_keeper"):
        service.sweep()
    assert db.keeper(PARENT.work_id).state == RUNNING
    assert "turning its wake off failed" in caplog.text and "wake is off" not in caplog.text
    db._conn.execute("DROP TRIGGER refuse")
    service.sweep()
    assert db.keeper(PARENT.work_id).state == STOPPED
    [told] = app.state.scheduled_messages.scheduled
    assert told.id == f"keeper-cutover:{PARENT.work_id}"
    # Note (b): the old route's filings are found by a list, which does not lag, and by
    # their own markers; filed again only when neither shows them.
    assert "gh issue list --state all --limit 50" in told.text and "not a search" in told.text
    assert "agentdeck-keeper-step:" in told.text and "A step of owner/repo#10" in told.text
    assert "File again only a part that none of these shows" in told.text
    assert [row for row in _rows(db) if row[0].startswith("keeper-wake:")] == []


def test_an_unsent_wake_goes_only_while_still_wanted(db, monkeypatch):
    """Note (a): just before its claim, a wake is checked again: still on in its period, its
    chat still the owner, and nothing said in that chat since it was stored."""
    leg = _leg()
    app = _sweep_app(db, monkeypatch, leg)
    assert db.keeper_on(PARENT.work_id, CHAT)
    keeper = db.keeper(PARENT.work_id)
    message = _wake(keeper, datetime.now(UTC))
    assert work_keeper.wake_wanted(app, message, leg)
    other = ScheduledMessage(
        id="x", chat_id=CHAT, text="t", due_at=message.due_at, created_at=message.due_at
    )
    assert work_keeper.wake_wanted(app, other, _leg(thinking=True)), "not a wake"
    # A newer message, a busy chat, a question waiting.
    assert not work_keeper.wake_wanted(app, message, _leg(quiet=timedelta(0) - timedelta(1)))
    assert not work_keeper.wake_wanted(app, message, _leg(thinking=True))
    assert not work_keeper.wake_wanted(app, message, _leg(question="Which?"))
    # A helper agent started after the wake was stored, under a background-command label.
    background = _leg(thinking=True, activity=BACKGROUND_TASK_ACTIVITY)
    assert work_keeper.wake_wanted(app, message, background)
    app.state.app_state.helpers.add(CHAT)
    assert not work_keeper.wake_wanted(app, message, background)
    app.state.app_state.helpers.clear()
    # Another chat owns the Work now.
    app.state.app_state.legs["claude_code:main:other"] = leg
    monkeypatch.setattr(
        work_router, "owner_of_issue", lambda *args, **kwargs: ("claude_code:main:other", "")
    )
    assert not work_keeper.wake_wanted(app, message, leg)
    monkeypatch.setattr(work_router, "owner_of_issue", lambda *args, **kwargs: (CHAT, ""))
    assert work_keeper.wake_wanted(app, message, leg)
    # Stopped, or on again in a new period.
    db.keeper_off(PARENT.work_id)
    assert not work_keeper.wake_wanted(app, message, leg)
    db.keeper_on(PARENT.work_id, CHAT)
    assert not work_keeper.wake_wanted(app, message, leg)
    # An unread store sends nothing.
    broken = SimpleNamespace(state=SimpleNamespace(db=None, app_state=app.state.app_state))
    assert not work_keeper.wake_wanted(broken, message, leg)


async def test_delivery_cancels_a_wake_no_longer_wanted_and_sends_one_still_wanted(db, monkeypatch):
    from test_quota_retry import _Injector

    from agentdeck.models import Capability, Session, SessionStatus

    session = Session(
        key=CHAT,
        account_key="claude_code:main",
        session_id="chat",
        status=SessionStatus.LIVE,
        chat_id=CHAT,
        capabilities=frozenset({Capability.INJECT}),
        last_message_at=datetime.now(UTC) - timedelta(hours=2),
    )
    app = _sweep_app(db, monkeypatch, session)
    assert db.keeper_on(PARENT.work_id, CHAT)
    keeper = db.keeper(PARENT.work_id)
    stored = _wake(keeper, datetime.now(UTC) - timedelta(minutes=1))
    assert db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, stored)

    async def dispatch(target):
        injector = _Injector()
        service = ScheduledMessageService(
            db,
            injector,
            lambda _chat: SimpleNamespace(account=object(), session=target, provider=object()),
            still_wanted=lambda message, leg: work_keeper.wake_wanted(app, message, leg),
        )
        await service.dispatch_due(datetime.now(UTC) + timedelta(days=1))
        await asyncio.gather(*service._chat_tasks.values())
        return injector

    # The person wrote in the chat after the wake was stored: cancelled, never sent.
    from dataclasses import replace

    spoken = replace(session, last_message_at=datetime.now(UTC))
    assert (await dispatch(spoken)).calls == []
    assert dict(_rows(db)) == {stored.id: "cancelled"}
    # A later quiet hour wakes again, and goes.
    later = _wake(keeper, datetime.now(UTC) + timedelta(hours=1, seconds=-1))
    later = replace(later, due_at=datetime.now(UTC), created_at=datetime.now(UTC))
    assert db.schedule_keeper_wake(PARENT.work_id, keeper.started_at, later)
    assert [call[0] for call in (await dispatch(session)).calls] == [CHAT]


def _delivery(event, payload, delivery_id="d1", stream="Owner/Repo"):
    return SimpleNamespace(event=event, payload=payload, stream=stream, delivery_id=delivery_id)


_LINK = "https://api.github.com/repos/owner/repo/issues/10"


_HELD = object()


class _Issues:
    """The issue cache: records by ``(repository, number)`` and the epic's held parts. It has
    no GitHub read at all, so an event that needed one could not find its parent."""

    def __init__(self, records, parts=None, fresh=True, github=_HELD):
        self.records, self.parts, self.fresh = records, parts, fresh
        # The list GitHub gives a re-read (#5354), held fresh: by default the held parts,
        # and None for a read that fails.
        self.github, self.reads = (parts if github is _HELD else github), 0

    def cached_issues(self, refs):
        return {ref: self.records[ref] for ref in refs if ref in self.records}

    def held_sub_issues(self, repository, number):
        return (tuple(self.parts), self.fresh) if self.parts is not None else (None, False)

    async def sub_issues_now(self, repository, number):
        self.reads += 1
        if self.github is None:
            return self.held_sub_issues(repository, number)[0], False
        self.parts, self.fresh = list(self.github), True
        return tuple(self.parts), True


def _events(db, issues, delivery, pulls=None, owner_of=None):
    return asyncio.run(
        work_keeper.epic_events(
            db,
            delivery,
            lambda repository, number: (pulls or {}).get(number),
            lambda repository, number, named: work_keeper.open_parent(
                issues, repository, number, named
            ),
            owner_of or (lambda work_id: CHAT if work_id == PARENT.work_id else None),
            lambda ref: work_keeper.current_sub_issues(issues, ref),
        )
    )


def test_a_part_closing_reopening_or_merging_tells_its_epics_chat(db):
    """The parent comes from the cache, never GitHub; only an open one is told (#5092)."""
    parts = [
        {"repository": "owner/repo", "number": 11, "state": "open"},
        {"repository": "owner/repo", "number": 12, "state": "closed"},
    ]
    records = {
        ("owner/repo", 10): {"state": "OPEN"},
        ("owner/repo", 11): {"state": "closed", "parent": _LINK},
        ("owner/repo", 12): {"state": "closed", "parent": _LINK},
        ("owner/repo", 99): {"state": "closed"},
    }
    issues = _Issues(records, parts)
    issue = {"number": 11, "state": "closed", "state_reason": "completed"}
    closed = _delivery("issues", {"action": "closed", "issue": issue})
    # The last part closing under a still-open epic: its chat measures the goal.
    issues.github = [{**parts[0], "state": "closed"}, parts[1]]
    [told] = _events(db, issues, closed)
    assert (told.id, told.chat_id) == ("epic-event:d1:owner/repo#11", CHAT)
    assert "owner/repo#11 of this epic: closed (completed). No part is open." in told.text
    assert EPIC_RESEARCH in told.text
    assert "close the epic only once it is met live" in told.text
    # The payload's own parent link; a reopen counts the part open again.
    linked = {"number": 12, "state": "open", "parent_issue_url": _LINK}
    issues.github = [parts[0], {**parts[1], "state": "open"}]
    [told] = _events(db, issues, _delivery("issues", {"action": "reopened", "issue": linked}, "d2"))
    assert EPIC_RESEARCH in told.text
    assert "owner/repo#12 of this epic: reopened. 2 parts still open." in told.text
    # A merged pull request of a part's Work.
    pull = {"action": "closed", "number": 5, "pull_request": {"merged": True}}
    merged = _delivery("pull_request", pull, "d3")
    issues.github = parts
    [told] = _events(db, issues, merged, {5: "owner/repo#11"})
    assert EPIC_RESEARCH in told.text
    assert "its pull request owner/repo#5 merged. 1 part still open." in told.text
    # Not merged, or no parent: nothing.
    assert _events(db, issues, _delivery("pull_request", {**pull, "pull_request": {}}, "d4")) == []
    orphan = {"number": 99, "state": "closed"}
    assert _events(db, issues, _delivery("issues", {"action": "closed", "issue": orphan})) == []
    # A closed epic, or one the cache never read, is told nothing, even when the payload
    # names it: a part reopening under a closed epic files no new work.
    for epic in ({"state": "closed"}, None):
        records[("owner/repo", 10)] = epic
        if epic is None:
            del records[("owner/repo", 10)]
        assert _events(db, issues, closed) == []
        reopened = _delivery("issues", {"action": "reopened", "issue": linked}, "d5")
        assert _events(db, issues, reopened) == []
    # A part the cache holds no record of: no parent, so nothing.
    records[("owner/repo", 10)] = {"state": "open"}
    del records[("owner/repo", 11)]
    assert _events(db, issues, closed) == []
    # A broken cache read tells nothing and raises nothing.
    broken = SimpleNamespace(cached_issues=lambda refs: 1 / 0)
    assert _events(db, broken, _delivery("issues", {"action": "reopened", "issue": linked})) == []
    # An epic closing turns its own hourly wake off.
    assert db.keeper_on(PARENT.work_id, CHAT)
    epic = {"number": 10, "state": "closed"}
    _events(db, issues, _delivery("issues", {"action": "closed", "issue": epic}, "d6"))
    assert db.keeper(PARENT.work_id).state == STOPPED


def test_an_unread_or_stale_parts_list_is_never_read_as_no_part_open(db):
    """Review of #5093: a cold cache gave "No part is open." on a part's pull request merging
    while that part was still open. Unknown is said as unknown, never as zero."""
    records = {
        ("owner/repo", 10): {"state": "open"},
        ("owner/repo", 11): {"state": "open", "parent": _LINK},
    }
    pull = {"action": "closed", "number": 5, "pull_request": {"merged": True}}
    merged = _delivery("pull_request", pull)
    issue = {"number": 11, "state": "closed"}
    closed = _delivery("issues", {"action": "closed", "issue": issue}, "d2")
    only = [{"repository": "owner/repo", "number": 11, "state": "open"}]
    for issues, merge_counts in (
        (_Issues(records), False),  # never read
        # Stale: it still shows the merged part open, a real count; its close gives none.
        (_Issues(records, only, fresh=False, github=None), True),
        (_Issues(records, [], fresh=False, github=None), False),
        (SimpleNamespace(cached_issues=_Issues(records).cached_issues), False),  # no list
    ):
        for delivery in (merged, closed):
            [told] = _events(db, issues, delivery, {5: "owner/repo#11"})
            assert EPIC_RESEARCH in told.text
            assert "No part is open" not in told.text, told.text
            if delivery is merged and merge_counts:
                assert "1 part still open by the deck's last list, which may be old" in told.text
                continue
            assert "cannot say how many are open" in told.text
            assert "close the epic only once its goal is met live" in told.text
    # A stale list that still shows another part open keeps its count, said as old.
    two = [*only, {"repository": "owner/repo", "number": 12, "state": "open"}]
    [told] = _events(db, _Issues(records, two, fresh=False, github=None), closed)
    assert EPIC_RESEARCH in told.text
    assert "1 part still open by the deck's last list, which may be old;" in told.text


def test_a_stale_parts_list_is_read_again_before_it_is_counted(db):
    """Epic #5322 (#5354): the held list still had #41 open, which had closed since, and
    lacked #49; "#49 closed. 2 parts still open" while GitHub had 1, and its reopen said 3
    while GitHub had 2. The list is read again first, even one the cache still calls fresh:
    the status cache may not have marked it out of date yet (#5356 helper checks)."""

    def part(number, state):
        return {"repository": "owner/repo", "number": number, "state": state}

    held = [part(25, "open"), part(41, "open")]
    github = [part(25, "open"), part(41, "closed"), part(49, "open")]
    after_close = [*github[:2], part(49, "closed")]
    records = {
        ("owner/repo", 10): {"state": "open"},
        ("owner/repo", 41): {"state": "CLOSED", "parent": _LINK},
        ("owner/repo", 49): {"state": "open", "parent": _LINK},
    }
    closed = _delivery("issues", {"action": "closed", "issue": {"number": 49, "state": "closed"}})
    reopen = {"action": "reopened", "issue": {"number": 49, "state": "open"}}
    reopened = _delivery("issues", reopen, "d2")
    for delivery, now, count in ((closed, after_close, "1 part"), (reopened, github, "2 parts")):
        for fresh in (False, True):
            issues = _Issues(records, held, fresh=fresh, github=now)
            [told] = _events(db, issues, delivery)
            assert f"{count} still open. Measure" in told.text, told.text
            assert issues.reads == 1
    # A backlog (#5356 review): a delivery read after a later one has changed the part again
    # counts what GitHub says now, never its own action over a current read.
    for delivery, now, count in ((closed, github, "2 parts"), (reopened, after_close, "1 part")):
        [told] = _events(db, _Issues(records, held, github=now), delivery)
        assert f"{count} still open. Measure" in told.text, told.text
    # The epic closes, or its chat changes, while the list is read: nobody is told.
    owners = {PARENT.work_id: CHAT}
    for change in (
        lambda: records.__setitem__(("owner/repo", 10), {"state": "closed"}),
        lambda: owners.__setitem__(PARENT.work_id, "claude_code:main:other"),
    ):
        issues = _Issues(records, held, github=github)
        read = issues.sub_issues_now

        async def racing(repository, number, read=read, change=change):
            change()
            return await read(repository, number)

        issues.sub_issues_now = racing
        assert _events(db, issues, closed, owner_of=owners.get) == []
        records[("owner/repo", 10)], owners[PARENT.work_id] = {"state": "open"}, CHAT
    # #49 is unlinked from the epic while the list is read (#5356 review): a current list
    # without it, or a failed read after the cache dropped its link, tells the epic nothing.
    # The good read runs before the cache hears of the unlink, so only the list says so.
    for now, cached in (
        (github[:2], {"state": "closed", "parent": _LINK}),
        (None, {"state": "closed"}),
    ):
        issues = _Issues(records, held, fresh=False, github=now)
        read = issues.sub_issues_now

        async def unlinked(repository, number, read=read, cached=cached):
            records[("owner/repo", 49)] = cached
            return await read(repository, number)

        issues.sub_issues_now = unlinked
        assert _events(db, issues, closed) == []
        records[("owner/repo", 49)] = {"state": "open", "parent": _LINK}
    # The read fails: #41's own record says it closed, and the count is said as old.
    issues = _Issues(records, held, fresh=False, github=None)
    [told] = _events(db, issues, closed)
    assert issues.reads == 1
    assert EPIC_RESEARCH in told.text
    assert "1 part still open by the deck's last list, which may be old;" in told.text
    # Its own record unread too: the list's state stands, still said as old.
    del records[("owner/repo", 41)]
    [told] = _events(db, _Issues(records, held, fresh=False, github=None), closed)
    assert "2 parts still open by the deck's last list, which may be old;" in told.text
    # A read that raises is the same as a failed one.
    issues = _Issues(records, held, fresh=False, github=None)

    async def broken(repository, number):
        raise RuntimeError("gh is down")

    issues.sub_issues_now = broken
    [told] = _events(db, issues, closed)
    assert "2 parts still open by the deck's last list" in told.text


def test_the_keeper_section_shows_each_parts_own_state(db):
    from agentdeck.web.routes_works import _keeper_panel
    from agentdeck.work_story import IN_PROGRESS, NEEDS_YOU

    parts = [
        {"repository": "owner/repo", "number": number, "title": title, "state": state}
        for number, title, state in ((20, "A", "open"), (21, "B", "open"), (22, "C", "closed"))
    ]

    def row(number, section, line):
        card = SimpleNamespace(work_id=WorkRef("owner/repo", number).work_id)
        status = SimpleNamespace(headline="headline")
        return SimpleNamespace(
            card=card, status=status, section=section, line=line, own=None, children=()
        )

    front = SimpleNamespace(
        rows=(row(20, NEEDS_YOU, "Waits for your answer"), row(21, IN_PROGRESS, ""))
    )
    issues = SimpleNamespace(held_sub_issues=lambda repository, number: (parts, True))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                db=db,
                work_overview=SimpleNamespace(overview=SimpleNamespace(front=front)),
                issues=issues,
            )
        )
    )
    panel = _keeper_panel(request, PARENT)
    assert (panel["on"], panel["open"]) == (False, 2)
    steps = {step["issue"]: step for step in panel["steps"]}
    # A part waiting on the person says so, as its front-page row does.
    assert (steps["owner/repo#20"]["work"], steps["owner/repo#20"]["needs_you"]) == (
        "Waits for your answer",
        True,
    )
    assert (steps["owner/repo#21"]["work"], steps["owner/repo#21"]["needs_you"]) == (
        "headline",
        False,
    )
    # A closed part shows no Work line; Start turns the panel on.
    assert (steps["owner/repo#22"]["closed"], steps["owner/repo#22"]["work"]) == (True, "")
    assert db.keeper_on(PARENT.work_id, CHAT)
    assert _keeper_panel(request, PARENT)["on"]


def test_an_epics_own_chat_hears_each_sub_issue_that_needs_the_person(db, monkeypatch):
    """#5028: the epic's owning chat is told once per stop, with the question, whether its
    hourly wake is on or not (#5092)."""
    from agentdeck import work_router
    from agentdeck.web.work_view import WorkOverviewService, open_parents

    stored: dict[str, object] = {}
    states: dict[str, str] = {}
    messages = SimpleNamespace(
        state_of=lambda message_id: states.get(
            message_id, "sent" if message_id in stored else None
        ),
        schedule=lambda message: stored.setdefault(message.id, message),
        unsent=lambda prefix: {},  # each relay counts as sent at once
    )
    state = SimpleNamespace(chat_identity_key=lambda key: key)
    app = SimpleNamespace(
        state=SimpleNamespace(db=db, scheduled_messages=messages, app_state=state)
    )
    owners = {PARENT.work_id: CHAT}
    monkeypatch.setattr(
        work_router,
        "owner_of_issue",
        lambda state, repo, number, projection=None: (
            (owners[f"github_issue:{repo}#{number}"], "")
            if f"github_issue:{repo}#{number}" in owners
            else None
        ),
    )
    facts = {
        PARENT.work_id: SimpleNamespace(record={"state": "OPEN"}),
        "github_issue:owner/repo#20": SimpleNamespace(record={"state": "closed"}),
    }
    parents = {
        "github_issue:owner/repo#11": PARENT.work_id,
        "github_issue:owner/repo#12": PARENT.work_id,
        "github_issue:owner/repo#13": PARENT.work_id,
        "github_issue:owner/repo#21": "github_issue:owner/repo#20",
        "github_issue:owner/repo#31": "github_issue:owner/repo#30",
    }
    overview = SimpleNamespace(
        projection=None, open_parents=open_parents(parents, facts), degraded=False
    )
    assert set(overview.open_parents) == {
        "github_issue:owner/repo#11",
        "github_issue:owner/repo#12",
        "github_issue:owner/repo#13",
    }
    # #5136: a read closed parent is listed as closed; #30, never read, is in neither.
    assert open_parents(parents, facts, state="closed") == {
        "github_issue:owner/repo#21": "github_issue:owner/repo#20"
    }
    rearmed: list[bool] = []
    service = SimpleNamespace(
        _app=app,
        _rearm=SimpleNamespace(set=lambda: rearmed.append(True)),
        _relay_owed=False,
    )
    service._withdraw_relays = lambda *args: WorkOverviewService._withdraw_relays(service, *args)

    def stop(number, at=1.0, chats=(), category="needs_answer", asks="box"):
        return SimpleNamespace(
            question_key=f"box-{number}-{at}",
            work_id=f"github_issue:owner/repo#{number}",
            key=f"github_issue:owner/repo#{number}@{at}:{category}",
            category=category,
            stopped_at=at,
            label="Needs answer",
            issue=f"owner/repo#{number}",
            title=f"Step {number}",
            page=f"/works/{number}",
            reason="Which colour?",
            chats=chats,
            asks=asks,
        )

    def tell(*stops):
        before = set(stored)
        WorkOverviewService._tell_keepers(service, list(stops), overview)
        return [stored[key] for key in stored if key not in before]

    # No keeper: the epic's chat hears, with the question; a closed parent's or an unknown
    # parent's child tells nobody, and nor does a stop whose own chat is the epic's.
    [told] = tell(stop(11), stop(21), stop(31), stop(12, chats=(CHAT,)))
    assert told.chat_id == CHAT and told.id.startswith("epic-ask:")
    assert "owner/repo#11" in told.text and 'question box: "Which colour?"' in told.text
    # #5050: it may answer for the person only at their word, by the route that marks it.
    assert "unless they told you in this chat to" in told.text
    # #5280: an empty list from a pass whose read failed is no reason to stay silent.
    assert (
        "/api/works/owner/repo/11/question: if its `complete` is true and no `asking` entry"
        in told.text
    )
    assert f'"for_owner_by": "{CHAT}"' in told.text
    # Its pick goes in the part's box through the advice route, as the epic's own chat.
    assert "PUT $AGENTDECK_URL/api/works/owner/repo/10/keeper/advice" in told.text
    assert '"step": "owner/repo#11"' in told.text
    assert '"from": "<your session token>"' in told.text
    assert "this chat's instructions" in told.text and "never the session key" in told.text
    # #5703: where each provider's chat has the token, and that nobody prints one.
    assert "an empty variable there is not a missing token" in told.text
    assert "report the missing token, print no token and skip the PUT" in told.text
    assert "the person still picks" in told.text and "you are how they hear of it" in told.text
    assert tell(stop(11)) == []
    # The hourly wake on or off changes nothing: a new stop (and a sub-issue added later)
    # reaches the epic's chat again, never under the keeper chat mode's own ids.
    assert db.keeper_on(PARENT.work_id, CHAT)
    assert [m.id[:9] for m in tell(stop(11, at=3.0), stop(13, at=3.0))] == ["epic-ask:"] * 2
    # A needs-you wait's own message for the stop names no question: it hides none (the
    # owner's pick, Simplify, #5535 review 7).
    digest = hashlib.sha256(stop(12, at=5.0).key.encode()).hexdigest()[:12]
    stored[f"wake-on:w1:{digest}"] = SimpleNamespace(chat_id=CHAT)
    assert len(tell(stop(12, at=5.0))) == 1 and tell(stop(12, at=5.0)) == []
    # Only a move into Needs answer with a known time tells the epic.
    assert tell(stop(11, at=6.0, category="ready_for_merge"), stop(11, at=0.0)) == []
    assert service._relay_at is None and rearmed == []
    # #5060: a Needs answer that asks nothing (a spec to approve, a Mac approval) never
    # reaches the epic, and keeps no pass waiting on it, however long it waits.
    now = datetime.now(UTC).timestamp()
    assert tell(stop(11, at=now - 600, asks="")) == []
    assert service._relay_at is None and rearmed == []
    # One that asks waits until it settled: a pass is planned for then, and tells only if it
    # still asks. The #1778 case went back to Working in 20 s: that pass finds no stop.
    assert tell(stop(13, at=now - 10)) == []
    assert service._relay_at == datetime.fromtimestamp(now + 80, UTC) and rearmed == [True]
    # A degraded pass at the settle time, which dropped that unread stop, keeps a retry a
    # settle later; the next complete pass that finds no stop plans none (#5063 review).
    overview.degraded = True
    assert tell() == [] and service._relay_at is not None
    assert service._relay_at.timestamp() >= now + 89
    overview.degraded = False
    assert tell() == [] and service._relay_at is None
    overview.degraded = True
    assert tell() == [] and service._relay_at is None
    overview.degraded = False
    # Settled, an open question in the sub-issue's chat says no box waits, and offers no
    # answering through a box.
    [chat] = tell(stop(13, at=now - 91, asks="chat"))
    assert "asks the person in its own chat" in chat.text and "Which colour?" in chat.text
    # Its check reads this one question by its ref, not the Work's attention or section, which
    # another question or a fold can hold up (#5280, #5535 review 12).
    assert "for_owner_by" not in chat.text and "answer_body" not in chat.text
    assert "keeper/advice" not in chat.text, "no box to pick in"
    ref = chat.id.rpartition(":")[2]
    assert f'no `asking` entry has the `ref` "{ref}", this question no longer asks' in chat.text
    assert f'"question": "{ref}"' in chat.text
    assert "needs_you" not in chat.text and "`attention`" not in chat.text
    # #5110: the person answers it through the epic, whose chat passes the answer on.
    assert "POST $AGENTDECK_URL/api/works/owner/repo/13/message" in chat.text
    assert "pass their answer on" in chat.text
    assert service._relay_at is None
    # Withdrawn while unsent once the sub-issue no longer asks (#5060), on a complete pass
    # only; a relay already sent, or one whose stop still asks, is left alone.
    cancelled: list[tuple[str, str]] = []
    sent = set(stored)  # those above count as sent
    waiting = lambda prefix="epic-ask:": {  # noqa: E731
        key: CHAT for key in stored if key.startswith(prefix) and key not in sent
    }
    messages.unsent = waiting

    def withdraw(message_id, chat_id):
        cancelled.append((message_id, chat_id))
        sent.add(message_id)

    messages.cancel = withdraw
    first, second = sorted(
        tell(stop(13, at=now - 200), stop(11, at=now - 200)), key=lambda m: "#11" in m.text
    )
    assert "#13" in first.text and "#11" in second.text
    overview.degraded = True
    tell()
    assert cancelled == [] and set(waiting()) == {first.id, second.id}
    overview.degraded = False
    # Still the same Needs answer stop, only no longer asking: withdrawn (#5535 review 6; an
    # answered question and an approval look the same). Asking again is told under a fresh
    # id, so a cancelled id no longer keeps that stop from being told (#5063 review).
    tell(stop(13, at=now - 200, asks=""), stop(11, at=now - 200))
    assert cancelled == [(first.id, CHAT)] and set(waiting()) == {second.id}
    sent.add(second.id)
    tell()
    assert cancelled == [(first.id, CHAT)] and waiting() == {}


def test_an_epic_hears_each_question_once_whatever_its_stop_time(db, monkeypatch):
    """#5535: a pass that could not read the boxes flips a sub-issue out of Needs answer for a
    few seconds; it comes back re-dated, and the same box must not reach the epic again."""
    from agentdeck import work_router
    from agentdeck.web.work_view import WorkOverviewService

    def stop_digest(stop_row):
        return hashlib.sha256(stop_row.key.encode()).hexdigest()[:12]

    stored: dict[str, object] = {}
    states: dict[str, str] = {}
    messages = SimpleNamespace(
        state_of=lambda key: states.get(key) or ("sent" if key in stored else None),
        schedule=lambda message: stored.setdefault(message.id, message),
        unsent=lambda prefix: {},
    )
    state = SimpleNamespace(chat_identity_key=lambda key: key)
    app = SimpleNamespace(state=SimpleNamespace(scheduled_messages=messages, app_state=state))
    monkeypatch.setattr(
        work_router, "owner_of_issue", lambda state, repo, number, projection=None: (CHAT, "")
    )
    overview = SimpleNamespace(
        projection=None,
        open_parents={"github_issue:owner/repo#11": PARENT.work_id},
        degraded=False,
    )
    service = SimpleNamespace(
        _app=app, _rearm=SimpleNamespace(set=lambda: None), _relay_owed=False
    )
    service._withdraw_relays = lambda *args: WorkOverviewService._withdraw_relays(service, *args)

    def stop(at, question="box-1", asks="box", reason="Comfort temp?"):
        return SimpleNamespace(
            work_id="github_issue:owner/repo#11",
            key=f"github_issue:owner/repo#11@{at}:needs_answer",
            category="needs_answer",
            stopped_at=at,
            label="Needs answer",
            issue="owner/repo#11",
            title="Step 11",
            page="/works/11",
            reason=reason,
            chats=(),
            asks=asks,
            question_key=question,
        )

    def tell(*stops):
        before = set(stored)
        WorkOverviewService._tell_keepers(service, list(stops), overview)
        return [stored[key] for key in stored if key not in before]

    # A1: told once; the same box under a re-dated stop tells nothing.
    [told] = tell(stop(1.0))
    assert tell(stop(2.0)) == []
    # A2: a new box from the same sub-issue is told.
    [again] = tell(stop(3.0, question="box-2"))
    assert again.id != told.id
    # A3: one with no name yet is not told, under this stop or another, and is told once when
    # it gets its name (review 18: told before, it was told again by that name).
    for at in (4.0, 5.0):
        for asks in ("chat", "box"):
            assert tell(stop(at, question="", asks=asks)) == []
    [named] = tell(stop(5.0, question="box-3"))
    assert tell(stop(5.5, question="box-3")) == [] and named.id != again.id
    # A4: a needs-you wait's message, keyed on the stop, does not hide a question.
    stored.clear()
    stored[f"wake-on:w1:{stop_digest(stop(9.0))}"] = SimpleNamespace(chat_id=CHAT)
    assert len(tell(stop(9.0, question="box-4"))) == 1
    # A relay from before #5535, keyed on its stop, is not read: the owner accepted telling
    # a question still asking at that deploy once more (mechanism check: Simplify).
    stored[f"epic-needs:{stop_digest(stop(9.2))}"] = SimpleNamespace(chat_id=CHAT)
    assert len(tell(stop(9.2, question="box-4z"))) == 1
    # A1 again, to another chat: the sub-issue moved to an epic another chat owns, or the
    # epic changed owner. The question it asks still reaches the chat that owns it now.
    stored.clear()
    [first_chat] = tell(stop(9.7, question="box-4y"))
    monkeypatch.setattr(
        work_router, "owner_of_issue", lambda state, repo, number, projection=None: ("c2", "")
    )
    [moved] = tell(stop(9.8, question="box-4y"))
    assert moved.chat_id == "c2" and moved.id != first_chat.id
    assert tell(stop(9.9, question="box-4y")) == []
    monkeypatch.setattr(
        work_router, "owner_of_issue", lambda state, repo, number, projection=None: (CHAT, "")
    )
    # A5: an unsent relay stays while the same box asks under a re-dated stop; it is withdrawn
    # once the stop asks nothing (#5535 review 6: an approval or an answered question looks
    # the same), and told again once, under a fresh id, if the box asks again.
    stored.clear()
    cancelled: list[str] = []
    waiting = lambda prefix="epic-ask:": {  # noqa: E731
        key: message.chat_id
        for key, message in stored.items()
        if key.startswith(prefix) and key not in states
    }
    messages.unsent = waiting

    def cancel(message_id, chat_id):
        assert stored[message_id].chat_id == chat_id
        cancelled.append(message_id)
        states[message_id] = "cancelled"

    messages.cancel = cancel
    [pending] = tell(stop(7.0))
    tell(stop(8.0))
    assert cancelled == [] and set(waiting()) == {pending.id}
    tell(stop(8.0, question="", asks=""))  # under the stop it last asked in, asking nothing
    assert cancelled == [pending.id] and waiting() == {}
    [again] = tell(stop(8.0))
    assert again.id == f"{pending.id}~1" and tell(stop(8.0)) == []
    tell()
    assert cancelled == [pending.id, again.id] and waiting() == {}
    # The same stop asking another question now: the answered one's relay is withdrawn.
    [answered] = tell(stop(10.0, question="box-5"))
    [current] = tell(stop(10.0, question="box-6"))
    assert answered.id in cancelled and set(waiting()) == {current.id}
    # Re-dated, asking the same box: kept, never cancelled, not told twice.
    cancelled.clear()
    states[current.id] = "sent"
    [kept] = tell(stop(11.0, question="box-7"))
    assert tell(stop(12.0, question="box-7")) == []
    assert cancelled == [] and set(waiting()) == {kept.id}
    # Out of Needs answer (Ready for merge, asking nothing): withdrawn.
    left = stop(13.0, question="", asks="")
    left.category = "ready_for_merge"
    tell(left)
    assert cancelled == [kept.id] and waiting() == {}
    # #5535 review: back in Needs answer with the same box after that withdrawal, it is told
    # again under a fresh id (the withdrawn one can never be stored again), and only once.
    [back] = tell(stop(14.0, question="box-7"))
    assert back.id == f"{kept.id}~1" and set(waiting()) == {back.id}
    assert tell(stop(15.0, question="box-7")) == []
    assert cancelled == [kept.id], "the fresh id still names the asking question"
    tell()
    [third] = tell(stop(16.0, question="box-7"))
    assert third.id == f"{kept.id}~2"
    # #5535 review 6: the same stop it asked in, now asking nothing (a chat question answered
    # and an approval waiting): withdrawn, not kept on the stop's time.
    tell(stop(16.0, question="", asks=""))
    assert cancelled[-1] == third.id and waiting() == {}
    # The sub-issue moves to an epic another chat owns while its relay waits unsent: the new
    # chat is told, and the old chat's relay is withdrawn rather than left queued.
    [old_chat] = tell(stop(18.0, question="box-8"))
    monkeypatch.setattr(
        work_router, "owner_of_issue", lambda state, repo, number, projection=None: ("c2", "")
    )
    [new_chat] = tell(stop(18.0, question="box-8"))
    assert new_chat.chat_id == "c2" and cancelled[-1] == old_chat.id
    assert set(waiting()) == {new_chat.id}
    assert tell(stop(19.0, question="box-8")) == [] and cancelled[-1] == old_chat.id
    # A relay is withdrawn when its question is not the one asking, named or not yet.
    assert tell(stop(20.0, question="", asks="chat")) == []
    assert cancelled[-1] == new_chat.id and waiting() == {}
    # #5535 review 9: however often it was withdrawn unsent, it is told when it asks again.
    for _ in range(60):
        assert len(tell(stop(21.0, question="box-9"))) == 1
        tell()
    # And a relay stored before a restart is withdrawn by the new process: the store says
    # what is unsent. One still asking, one already sent and another message stay.
    app.state.scheduled_messages = SimpleNamespace(
        state_of=db.scheduled_message_state,
        schedule=db.record_scheduled_message,
        unsent=db.unsent_scheduled_message_chats,
        cancel=db.cancel_scheduled_message,
    )

    def run(*stops):
        fresh = SimpleNamespace(_app=app, _rearm=service._rearm, _relay_owed=False)
        fresh._withdraw_relays = lambda *a: WorkOverviewService._withdraw_relays(fresh, *a)
        WorkOverviewService._tell_keepers(fresh, list(stops), overview)

    now = datetime.now(UTC)
    db.record_scheduled_message(ScheduledMessage("other:1", CHAT, "x", now, now))
    run(stop(22.0, question="box-10"))
    [(queued, chat_id)] = db.unsent_scheduled_message_chats("epic-ask:").items()
    assert chat_id == "c2"
    run(stop(23.0, question="box-10"))
    assert db.scheduled_message_state(queued) == "scheduled"
    # #5535 review 11: each question of a Work is told by itself, also one that starts while
    # another stays open, or stands beside a status that asks nothing. It stays queued
    # whichever comes first, and is withdrawn once it alone stops asking.
    def both(at, first, *others, asks="box"):
        behind = tuple(stop(at, question=q, reason=f"{q}?") for q in others)
        return SimpleNamespace(
            **vars(stop(at, question=first, asks=asks)), also_asking=behind
        )

    def unsent():
        return set(db.unsent_scheduled_message_chats("epic-ask:"))

    run(both(24.0, "box-10", "box-11"))
    [added] = unsent() - {queued}
    [(told,)] = db._query("SELECT message FROM scheduled_messages WHERE id = ?", (added,))
    assert queued in unsent() and "box-11?" in told
    run(both(25.0, "box-11", "box-10"))
    assert unsent() == {queued, added}
    run(both(26.0, "", "box-11", asks=""))
    assert unsent() == {added} and db.scheduled_message_state(queued) == "cancelled"
    run(stop(27.0, question="box-11"))
    assert unsent() == {added}
    # Review 16: a relay queued before #5535 names no question, so it is withdrawn, whether
    # its sub-issue still asks (told anew, once) or not; not on a pass that missed a read.
    db.record_scheduled_message(ScheduledMessage("epic-needs:old", CHAT, "x", now, now))
    for degraded in (True, False):
        overview.degraded = degraded
        run(stop(28.0, question="box-11"))
        left = db.unsent_scheduled_message_chats("epic-needs:")
        assert set(left) == ({"epic-needs:old"} if degraded else set())
        assert unsent() == {added}
    run()
    assert unsent() == set() and db.scheduled_message_state(added) == "cancelled"
    assert db.scheduled_message_state("other:1") == "scheduled"
