"""Every change of a Work's front-page status is logged, with the facts behind it (#2751).

The overview pass reclassifies every Work every few seconds; the log keeps one row each time
a Work's section, Needs you category, status kind or tone changes, so a wrong or flapping
"Needs you" can be traced afterwards.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from deck_chat_guide import guide_holds

from agentdeck.work_status_log import (
    GONE,
    PRUNE_BATCH,
    PRUNE_BATCH_WAIT_S,
    PRUNE_IDLE_WAIT_S,
    StatusPoint,
    changes,
    flaps,
    prune_forever,
)

NOW = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
A = "github_issue:eerovil/agentdeck#1"
B = "github_issue:eerovil/agentdeck#2"


def _row(
    work_id=A,
    *,
    section="needs_you",
    category="needs_answer",
    kind="chat_question",
    tone="attention",
    headline="Needs answer",
    **card,
):
    attention = (
        SimpleNamespace(category=category, label=headline) if section == "needs_you" else None
    )
    chat = SimpleNamespace(
        session_key="claude_code:main:s1",
        state="waiting",
        asks=True,
        question="Which one?",
        interaction="",
        recovering=False,
    )
    fields = {
        "work_id": work_id,
        "attention": (chat,),
        "working_count": 0,
        "run_state": "ended",
        **card,
    }
    return SimpleNamespace(
        card=SimpleNamespace(**fields),
        section=section,
        attention=attention,
        status=SimpleNamespace(kind=kind, tone=tone, headline=headline, you="Answer it"),
    )


def _active(work_id=A):
    return _row(
        work_id,
        section="active",
        category="",
        kind="",
        tone="active",
        headline="Working",
        working_count=1,
    )


# --- the rule ------------------------------------------------------------------------------------


def test_a_first_sighting_and_each_change_is_a_row_and_nothing_else_is():
    first = changes({}, [_row()], now=NOW, pid=7, revision="abc")
    (row,) = first
    assert (row.section, row.category, row.kind, row.tone) == (
        "needs_you",
        "needs_answer",
        "chat_question",
        "attention",
    )
    assert row.prev_section == "" and row.pid == 7 and row.revision == "abc"
    assert row.why["chats"][0]["session_key"] == "claude_code:main:s1"
    assert row.why["chats"][0]["asks"] is True and "working_count" not in row.why

    last = {A: row}
    # Same status again, even with another headline: nothing to log.
    assert changes(last, [_row(headline="Needs answer now")], now=NOW) == []
    # A section, a category, a kind or a tone change is a row each.
    for moved in (
        _active(),
        _row(category="needs_review"),
        _row(kind="chat_stopped"),
        _row(tone="problem"),
    ):
        (change,) = changes(last, [moved], now=NOW + timedelta(seconds=10))
        assert change.prev_section == "needs_you" and change.prev_category == "needs_answer"
        assert change.key != row.key


def test_a_work_the_pass_no_longer_builds_is_logged_gone_once():
    (row,) = changes({}, [_row()], now=NOW)
    (gone,) = changes({A: row}, [], now=NOW + timedelta(minutes=1), degraded=("cached_pulls",))
    assert gone.section == GONE and gone.prev_section == "needs_you"
    assert gone.degraded == ("cached_pulls",)
    assert changes({A: gone}, [], now=NOW + timedelta(minutes=2)) == []
    # Coming back is a row again.
    (back,) = changes({A: gone}, [_row()], now=NOW + timedelta(minutes=3))
    assert back.prev_section == GONE and back.section == "needs_you"


# --- flaps ---------------------------------------------------------------------------------------


def _at(seconds, section, category="", work_id=A, kind=""):
    return StatusPoint(work_id, NOW + timedelta(seconds=seconds), section, category, kind)


def test_a_short_trip_into_needs_you_and_back_is_a_flap_and_a_long_one_is_not():
    rows = [
        _at(0, "active"),
        _at(10, "needs_you", "needs_answer"),
        _at(40, "active"),
        _at(1000, "needs_you", "needs_answer"),
        _at(2000, "active"),
    ]
    (flap,) = flaps(rows, within=timedelta(minutes=5))
    assert flap["to"] == {"section": "needs_you", "category": "needs_answer"}
    assert flap["from"] == {"section": "active", "category": ""}
    assert flap["seconds"] == 30.0


def test_out_and_back_and_a_category_bounce_are_flaps_and_kind_changes_do_not_split():
    rows = [
        _at(0, "needs_you", "needs_answer"),
        _at(5, "active"),
        _at(8, "active", kind="waiting_job"),  # same span
        _at(20, "needs_you", "needs_answer"),
        _at(25, "needs_you", "needs_retry"),
        _at(30, "needs_you", "needs_answer"),
        _at(0, "active", work_id=B),
        _at(10, "needs_you", "needs_review", work_id=B),  # never came back: no flap
    ]
    found = flaps(rows, within=timedelta(seconds=60))
    assert [(f["work_id"], f["kind"], f["to"]["section"], f["to"]["category"]) for f in found] == [
        (A, "into_needs_you", "needs_you", "needs_answer"),
        (A, "out_of_needs_you", "active", ""),
        (A, "bounce", "needs_you", "needs_retry"),
    ]
    assert [f["seconds"] for f in found] == [5.0, 15.0, 5.0]
    assert found[1]["from"] == {"section": "needs_you", "category": "needs_answer"}


def test_a_needs_you_visit_is_one_trip_whatever_its_category_does_inside():
    rows = [
        _at(0, "active"),
        _at(5, "needs_you", "needs_answer"),
        _at(10, "needs_you", "needs_retry"),
        _at(15, "active"),
    ]
    (flap,) = flaps(rows, within=timedelta(seconds=60))
    assert flap["kind"] == "into_needs_you" and flap["seconds"] == 10.0
    assert flap["from"] == {"section": "active", "category": ""}
    assert flap["then"] == {"section": "active", "category": ""}


def test_a_needs_you_visit_that_leaves_somewhere_else_is_still_a_trip():
    rows = [
        _at(0, "active"),
        _at(5, "needs_you", "needs_answer"),
        _at(20, "finished"),
    ]
    (flap,) = flaps(rows, within=timedelta(seconds=60))
    assert flap["kind"] == "into_needs_you" and flap["seconds"] == 15.0
    assert flap["then"] == {"section": "finished", "category": ""}
    # Gone from the overview counts as leaving too.
    gone = [_at(0, "needs_you", "needs_answer"), _at(30, GONE)]
    (flap,) = flaps(gone, within=timedelta(seconds=60))
    assert flap["then"]["section"] == GONE
    # A trip between two other sections and back is a bounce.
    (flap,) = flaps(
        [_at(0, "active"), _at(5, "finished"), _at(9, "active")], within=timedelta(seconds=60)
    )
    assert flap["kind"] == "bounce" and flap["to"]["section"] == "finished"


# --- the store -----------------------------------------------------------------------------------


def test_rows_are_durable_newest_per_work_is_readable_and_old_ones_are_pruned(tmp_path):
    from agentdeck.db import Db

    path = tmp_path / "control.sqlite3"
    db = Db(path)
    now = datetime.now(UTC)
    old = StatusPoint(A, now - timedelta(days=31), "active")
    first = StatusPoint(
        A,
        now - timedelta(minutes=2),
        "needs_you",
        "needs_answer",
        why={"working_count": 0, "chats": [{"state": "waiting"}]},
        degraded=("runtime/jobs",),
        pid=3,
        revision="r1",
    )
    second = StatusPoint(A, now - timedelta(minutes=1), "active", prev_section="needs_you")
    other = StatusPoint(B, now, "finished")
    db.append_work_status_log([old, first, second, other])

    reopened = Db(path)
    assert reopened.work_status_log(work_id=A) == [old, first, second], "opening deletes nothing"
    assert reopened.prune_work_status_log(100) == 1
    assert reopened.work_status_log(work_id=A) == [first, second]
    assert reopened.work_status_log(since=now - timedelta(seconds=90)) == [second, other]
    assert reopened.work_status_log(limit=1) == [other]
    assert reopened.latest_work_status_points() == {A: second, B: other}


def test_prune_takes_a_limited_batch_of_the_oldest_rows_past_the_limit(tmp_path, monkeypatch):
    from agentdeck import db as db_module
    from agentdeck.db import Db

    path = tmp_path / "control.sqlite3"
    db = Db(path)
    now = datetime(2026, 11, 5, 12, tzinfo=UTC)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(db_module, "datetime", Frozen)
    cutoff = now - timedelta(days=30)
    oldest = StatusPoint(A, cutoff - timedelta(days=2), "active")
    older = StatusPoint(B, cutoff - timedelta(days=1), "active")
    at_cutoff = StatusPoint(A, cutoff, "finished")
    db.append_work_status_log([older, oldest, at_cutoff])

    assert db.prune_work_status_log(1) == 1
    assert db.work_status_log() == [older, at_cutoff], "the oldest by time, not by id"
    assert db.prune_work_status_log(5) == 1
    assert Db(path).prune_work_status_log(5) == 0, "an overlapping worker finds nothing left"
    assert db.work_status_log() == [at_cutoff], "a row exactly at the limit stays"


def test_newest_per_work_is_by_time_then_id_and_seeks_rather_than_scans(tmp_path):
    from agentdeck.db import Db

    db = Db(tmp_path / "control.sqlite3")
    assert db.latest_work_status_points() == {}

    now = datetime.now(UTC)
    late = StatusPoint(A, now, "active")
    written_after = StatusPoint(A, now - timedelta(seconds=5), "finished")
    tied_first = StatusPoint(B, now, "active")
    tied_second = StatusPoint(B, now, "finished")
    only = StatusPoint("github_issue:o/r#3", now, "needs_you")
    db.append_work_status_log([late, written_after, tied_first, tied_second, only])

    assert db.latest_work_status_points() == {
        A: late,
        B: tied_second,
        only.work_id: only,
    }

    # #4114: a scan of this table under ``Db._lock`` froze the web after every deploy.
    statements: list[str] = []
    db._conn.set_trace_callback(statements.append)
    db.latest_work_status_points()
    db._conn.set_trace_callback(None)
    (statement,) = statements
    plan = [row[3] for row in db._conn.execute(f"EXPLAIN QUERY PLAN {statement}")]
    assert not [step for step in plan if step.startswith("SCAN work_status_log")], plan


@pytest.mark.parametrize(
    ("deleted", "wait"),
    [
        (PRUNE_BATCH, PRUNE_BATCH_WAIT_S),
        (PRUNE_BATCH - 1, PRUNE_IDLE_WAIT_S),
        (None, PRUNE_IDLE_WAIT_S),
    ],
)
async def test_prune_forever_goes_on_soon_only_after_a_full_batch(deleted, wait, caplog):
    class Stop(Exception):
        pass

    class Log:
        limits: list[int] = []

        def prune_work_status_log(self, limit: int) -> int:
            self.limits.append(limit)
            if deleted is None:
                raise sqlite3.OperationalError("database is locked")
            return deleted

    waits: list[float] = []

    async def stop_after_two(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            raise Stop

    with pytest.raises(Stop):
        await prune_forever(Log(), stop_after_two)

    assert waits == [wait, wait]
    assert Log.limits == [PRUNE_BATCH, PRUNE_BATCH]
    assert ("database is locked" in caplog.text) == (deleted is None)


@pytest.mark.asyncio
async def test_no_overview_is_built_before_every_accounts_first_scan(monkeypatch):
    """#2760: each web restart built an overview while the accounts were still being scanned,
    dropping every finished Work only an unscanned chat names (1,225 logged gone). Every build
    goes through ``refresh``, so the background loop, a Work opened and an action all wait."""
    from agentdeck.web import work_view
    from agentdeck.web.work_view import WorkOverview, WorkOverviewService

    scanned = False

    async def wait_initial_scans(timeout: float) -> bool:
        return scanned

    built: list[bool] = []

    async def load(app, **kwargs):
        built.append(scanned)
        return WorkOverview(other_hidden=len(built) - 1)

    bus = SimpleNamespace(publish=lambda topic: None)
    state = SimpleNamespace(
        collector=SimpleNamespace(wait_initial_scans=wait_initial_scans),
        app_state=SimpleNamespace(bus=bus),
    )
    service = WorkOverviewService(SimpleNamespace(state=state))
    monkeypatch.setattr(work_view, "load_work_overview", load)

    assert await service.refresh() is False
    assert await service.current() == WorkOverview() and built == []
    scanned = True
    await service.current()
    assert built == [True]

    # #3108: a page load waits briefly for a stale overview's rebuild, rather than painting
    # the old cards and swapping in the new ones a moment later.
    service._stale = True
    assert (await service.current(wait=2.0)).other_hidden == 1 and built == [True, True]


@pytest.mark.asyncio
async def test_a_front_page_open_is_not_held_for_a_slow_rebuild(monkeypatch):
    # #4639: the old cards are served, and the rebuild goes on behind the page.
    from agentdeck.web import routes_pages, work_view
    from agentdeck.web.work_view import WorkOverview, WorkOverviewService

    release = asyncio.Event()

    async def slow(app, **kwargs):
        await release.wait()
        return WorkOverview(other_hidden=2)

    async def scanned(timeout: float) -> bool:
        return True

    state = SimpleNamespace(
        collector=SimpleNamespace(wait_initial_scans=scanned),
        app_state=SimpleNamespace(bus=SimpleNamespace(publish=lambda topic: None)),
    )
    service = WorkOverviewService(SimpleNamespace(state=state))
    service.overview = WorkOverview(other_hidden=1)
    monkeypatch.setattr(work_view, "load_work_overview", slow)

    # The limit asked for, not the time it took: a busy host can hold the event loop for
    # most of a second on its own (#5668).
    limits: list[float | None] = []
    real_wait = asyncio.wait

    async def wait(tasks, *, timeout=None, **kwargs):
        if service._soon in tasks:  # not a wait of another test's leftover task
            limits.append(timeout)
        return await real_wait(tasks, timeout=timeout, **kwargs)

    monkeypatch.setattr(asyncio, "wait", wait)
    assert routes_pages.FRESH_WAIT_S < 1.0
    async with asyncio.timeout(30):  # only so that a page held for the rebuild fails, not hangs
        assert (await service.front_page(wait=routes_pages.FRESH_WAIT_S)).other_hidden == 1
    assert limits == [routes_pages.FRESH_WAIT_S] and not service._soon.done()
    release.set()
    await service._soon
    assert service.overview.other_hidden == 2


def _first_build(monkeypatch, outcomes=()):
    """A service with no overview, whose builds wait for ``release``; each build takes its
    own entry of ``outcomes`` (an exception to raise) before the default of succeeding."""
    from agentdeck.web import work_view
    from agentdeck.web.work_view import WorkOverview, WorkOverviewService

    release = asyncio.Event()
    built: list[int] = []

    async def load(app, **kwargs):
        built.append(len(built) + 1)
        number = built[-1]
        await release.wait()
        if number <= len(outcomes) and outcomes[number - 1] is not None:
            raise outcomes[number - 1]
        return WorkOverview(other_hidden=number)

    state = SimpleNamespace(
        app_state=SimpleNamespace(bus=SimpleNamespace(publish=lambda topic: None)),
    )
    monkeypatch.setattr(work_view, "load_work_overview", load)
    return WorkOverviewService(SimpleNamespace(state=state)), release, built


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
async def test_front_pages_and_stream_share_a_slow_first_build(monkeypatch, startup):
    service, release, built = _first_build(monkeypatch)
    running = asyncio.create_task(service.refresh()) if startup else None
    visitor = asyncio.create_task(service.front_page(wait=10))
    assert await service.front_page(wait=0) is None
    service.connected()
    visitor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await visitor
    assert service.overview is None and built == [1]
    release.set()
    assert (await service.front_page(wait=1)).other_hidden == 1
    if running:
        await running
    assert built == [1]


@pytest.mark.asyncio
async def test_next_visit_retries_a_cancelled_first_build(monkeypatch):
    service, release, built = _first_build(monkeypatch)
    assert await service.front_page(wait=0) is None
    service._soon.cancel()
    with pytest.raises(asyncio.CancelledError):
        await service._soon
    release.set()
    assert (await service.front_page(wait=1)).other_hidden == 2
    assert built == [1, 2]


@pytest.mark.asyncio
async def test_change_before_first_task_runs_still_builds_after_startup(monkeypatch):
    service, release, built = _first_build(monkeypatch)
    service.connected()
    service.refresh_soon()
    release.set()
    await service.refresh()
    await service._soon
    assert built == [1, 2]


@pytest.mark.asyncio
async def test_first_list_still_rebuilds_for_a_change(monkeypatch):
    service, release, built = _first_build(monkeypatch)
    assert await service.front_page(wait=0) is None
    assert built == [1]
    service.refresh_soon()
    release.set()
    await service._soon
    assert built == [1, 2]


@pytest.mark.asyncio
async def test_watched_first_list_retries_after_scan_and_failure(monkeypatch):
    from agentdeck.web import work_view

    service, release, built = _first_build(monkeypatch, [RuntimeError("failed")])
    scans = iter([False, True, True])

    async def scanned(app):
        return next(scans)

    monkeypatch.setattr(work_view, "sessions_scanned", scanned)
    monkeypatch.setattr(service, "_watched", lambda: True)
    monkeypatch.setattr(service, "RETRY_MIN_S", 0.001)
    release.set()
    assert (await service.front_page(wait=1)).other_hidden == 2
    assert built == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["refresh", "current"])
async def test_pages_with_no_overview_share_the_build_already_running(monkeypatch, first):
    """#5629: after a deploy each waiting page ran a full build of its own behind the one
    already running (33 s for one front page). ``refresh`` is what the background loop runs."""
    service, release, built = _first_build(monkeypatch)
    running = asyncio.create_task(getattr(service, first)())
    await asyncio.sleep(0)
    pages = [asyncio.create_task(service.current()) for _ in range(3)]
    await asyncio.sleep(0)
    # A change that comes during the shared build still owes the next one.
    changed = service._stale_since = NOW
    service._stale = True
    release.set()
    await running
    assert [(await page).other_hidden for page in pages] == [1, 1, 1] and built == [1]
    assert service._due() and service._stale_since == changed

    # A change, a retry or a forced rebuild always builds, with an overview there or not.
    await service.refresh()
    assert built == [1, 2] and not service._due()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["fails", "cancelled"])
async def test_a_page_builds_when_the_build_it_waited_for_stored_nothing(monkeypatch, ending):
    outcome = RuntimeError("no build") if ending == "fails" else None
    service, release, built = _first_build(monkeypatch, [outcome])
    running = asyncio.create_task(service.current())
    await asyncio.sleep(0)
    pages = [asyncio.create_task(service.current()) for _ in range(2)]
    await asyncio.sleep(0)
    if ending == "cancelled":
        running.cancel()
    release.set()
    with pytest.raises(RuntimeError if outcome else asyncio.CancelledError):
        await running
    assert [(await page).other_hidden for page in pages] == [2, 2] and built == [1, 2]


# --- through the deck ----------------------------------------------------------------------------


def _deck(tmp_path, monkeypatch):
    from test_work_hidden import _deck as hidden_deck

    app, _record = hidden_deck(tmp_path, monkeypatch)
    return app


@pytest.mark.asyncio
async def test_the_overview_logs_a_change_once_and_a_restart_logs_nothing_new(
    tmp_path, monkeypatch
):
    from test_work_ui import WORK

    app = _deck(tmp_path, monkeypatch)
    await app.state.work_overview.current()
    (row,) = app.state.control_db.work_status_log(work_id=WORK.work_id)
    assert row.section == "needs_you" and row.category
    assert row.pid is not None and row.why

    await app.state.work_overview.refresh()
    assert len(app.state.control_db.work_status_log(work_id=WORK.work_id)) == 1

    # A new web process starts from the log itself, so it does not log the Work again.
    app.state.work_status_points = None
    app.state.work_overview.overview = None
    await app.state.work_overview.refresh()
    assert len(app.state.control_db.work_status_log(work_id=WORK.work_id)) == 1


@pytest.mark.asyncio
async def test_a_read_that_failed_during_the_pass_is_named_on_the_row(tmp_path, monkeypatch):
    from test_work_ui import WORK

    app = _deck(tmp_path, monkeypatch)

    monkeypatch.setattr(app.state.control_db, "work_backfill", lambda *_args: "not JSON")
    await app.state.work_overview.current()
    (row,) = app.state.control_db.work_status_log(work_id=WORK.work_id)
    assert "signoff_cutoff" in row.degraded


@pytest.mark.asyncio
async def test_an_unreadable_issue_cache_fails_the_pass_instead_of_reopening_works(
    tmp_path, monkeypatch
):
    """Without the issue records every closed or parked Work reads as open and stopped: the
    pass logs nothing and keeps the last overview rather than show that (#3553)."""
    from test_work_ui import WORK

    app = _deck(tmp_path, monkeypatch)
    kept = await app.state.work_overview.current()
    before = app.state.control_db.work_status_log(work_id=WORK.work_id)

    def broken(refs):
        raise OSError("database is locked")

    app.state.issues.cached_issues = broken
    with pytest.raises(OSError):
        await app.state.work_overview.refresh()
    assert app.state.work_overview.overview is kept
    assert app.state.control_db.work_status_log(work_id=WORK.work_id) == before


async def test_prune_forever_stops_on_cancel_and_the_web_lifespan_runs_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from agentdeck import work_status_log

    class Log:
        def prune_work_status_log(self, limit: int) -> int:
            return 0

    task = asyncio.create_task(prune_forever(Log()))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    seen: list[str] = []

    async def recorded(db) -> None:
        seen.append("started")
        try:
            await asyncio.Event().wait()
        finally:
            seen.append("stopped")

    monkeypatch.setattr(work_status_log, "prune_forever", recorded)
    with TestClient(_deck(tmp_path, monkeypatch)):
        assert seen == ["started"]
    assert seen == ["started", "stopped"]


def test_the_routes_read_the_log_and_its_flaps(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_work_ui import WORK

    app = _deck(tmp_path, monkeypatch)
    now = datetime.now(UTC)
    work = WORK.work_id
    app.state.control_db.append_work_status_log(
        [
            StatusPoint(work, now - timedelta(seconds=60), "active"),
            StatusPoint(
                work,
                now - timedelta(seconds=50),
                "needs_you",
                "needs_answer",
                prev_section="active",
            ),
            StatusPoint(work, now - timedelta(seconds=40), "active", prev_section="needs_you"),
            StatusPoint(A, now - timedelta(seconds=30), "finished"),
        ]
    )
    client = TestClient(app)

    body = client.get(
        "/api/works/status-log", params={"work": f"{WORK.repository}#{WORK.number}"}
    ).json()
    assert body["work_id"] == work
    guide_holds("GET /api/works/status-log", body)
    assert [row["section"] for row in body["rows"]] == ["active", "needs_you", "active"]
    every = client.get("/api/works/status-log").json()["rows"]
    assert len(every) >= 4
    since = (now - timedelta(seconds=35)).isoformat()
    assert [
        row["work_id"]
        for row in client.get("/api/works/status-log", params={"since": since}).json()["rows"]
    ] == [A]
    helsinki = (now - timedelta(seconds=35)).astimezone(timezone(timedelta(hours=3))).isoformat()
    assert [
        row["work_id"]
        for row in client.get("/api/works/status-log", params={"since": helsinki}).json()["rows"]
    ] == [A]
    assert client.get("/api/works/status-log", params={"since": "yesterday"}).status_code == 400
    assert client.get("/api/works/status-log", params={"work": "nonsense"}).status_code == 400

    flapped = client.get("/api/works/status-log/flaps", params={"work": work}).json()
    assert flapped["count"] == 1
    assert flapped["flaps"][0]["kind"] == "into_needs_you"
    assert flapped["flaps"][0]["to"]["section"] == "needs_you"
    assert flapped["flaps"][0]["seconds"] == 10.0
    assert (
        client.get("/api/works/status-log/flaps", params={"work": work, "within": 5}).json()[
            "count"
        ]
        == 0
    )

    # #4827: one read for how the Work is going, from what the deck holds; newest log first.
    from agentdeck.work_resolution import WorkResolution

    app.state.control_db.set_work_resolution(
        WorkResolution(work, "The bug.", "The fix.", "", "", background="The thing.")
    )
    worker = app.state.app_state.sessions["claude_code:test:worker"]
    worker.last_text = "Opened the pull request. Waiting for review."
    worker.last_role, worker.last_message_at = "agent", now
    status = client.get(f"/api/works/{WORK.repository}/{WORK.number}").json()
    guide_holds("GET /api/works/<owner>/<repo>/<n>", status)
    assert status["work_id"] == work and status["listed"] and status["title"]
    assert status["section"] == "needs_you" and status["bucket"] and status["headline"]
    # #5280: what it waits on the person for, which a folded sub-issue's section does not say.
    assert status["attention"] == status["status_log"][0]["category"] != ""
    assert status["ready"] is app.state.collector.initial_scans_finished()
    # A missing Work or question means it does not ask only on a pass with every read working:
    # not on one whose read failed, nor on the empty answer before the first build.
    service = app.state.work_overview
    built = service.overview
    for overview, complete in (
        (replace(built, cards=(), degraded=("runtime_interactions",)), False),
        (None, False),
        (replace(built, degraded=()), True),
    ):
        service.overview = overview
        with monkeypatch.context() as patch:
            patch.setattr(service, "refresh", AsyncMock())
            patch.setattr(service, "_due", lambda: False)
            for path in ("", "/question"):
                read = client.get(f"/api/works/{WORK.repository}/{WORK.number}{path}").json()
                assert read["complete"] is complete and read["listed"] is complete, path
    service.overview = built
    assert status["summary"]["background"] == "The thing."
    assert (status["summary"]["problem"], status["summary"]["solution"]) == ("The bug.", "The fix.")
    # The overview's own pass logged the newest row, needs_you; the three written above follow.
    stamps = [row["at"] for row in status["status_log"]]
    assert stamps == sorted(stamps, reverse=True)
    assert [row["section"] for row in status["status_log"]] == [
        "needs_you",
        "active",
        "needs_you",
        "active",
    ]
    assert status["last_reply"]["first_sentence"] == "Opened the pull request."
    assert status["last_reply"]["session_key"] == "claude_code:test:worker"
    assert status["last_reply"]["at"] == now.isoformat()
    # The person wrote after it: the sentence is still the agent's, but its time is not known.
    worker.last_role = "user"
    later = client.get(f"/api/works/{WORK.repository}/{WORK.number}").json()["last_reply"]
    assert later["first_sentence"] == "Opened the pull request." and later["at"] is None
    assert isinstance(status["questions"], list) and status["pull_requests"] == []
    unknown = client.get(f"/api/works/{WORK.repository}/99999").json()
    assert not unknown["listed"] and unknown["last_reply"] is None
    assert unknown["section"] == unknown["attention"] == ""
    assert unknown["summary"]["problem"] == "" and unknown["status_log"] == []
