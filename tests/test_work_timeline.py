"""The Work page's timeline and its "who had it" bar (#5948), from the rows the deck keeps.

Rows are written in the shapes production writes them (``work_lifecycle``, ``work_ready``,
``work_actions`` results, ``work_status_log`` and kept issue comments).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.templating import Jinja2Templates

from agentdeck import work_timeline
from agentdeck.db import ChatNote, Db
from agentdeck.web import render
from agentdeck.web.work_view import SECTION_INPUTS, WorkDetail, WorkRef, work_timeline_of
from agentdeck.work_status_log import StatusPoint

REPO = "o/r"
WORK = f"github_issue:{REPO}#5"
PULL = f"{REPO}#6"
HEAD = "a" * 40


def at(minute: int) -> str:
    return datetime(2026, 12, 20, 9, minute, tzinfo=UTC).isoformat()


@pytest.fixture
def store(tmp_path):
    db = Db(tmp_path / "deck.db", 30)
    yield db
    db.close()


def _write(store: Db) -> None:
    """One Work's life: start, PR, Ready, review pass, merge, live check, completed."""
    rows = {
        "work_lifecycle (work_id, event, at, detail)": [
            (WORK, "started", at(0), json.dumps({"session_key": "claude_code:main:s1"})),
            (WORK, "completed", at(30), json.dumps({"merges": {PULL: "b" * 40}})),
        ],
        "work_pull_links (work_id, pull, target, event, at)": [
            (WORK, PULL, "master", "add", at(5)),
        ],
        "work_ready (work_id, chat, pulls, membership_seq, considered, attestation, at)": [
            (WORK, "c1", json.dumps({PULL: [HEAD, "master"]}), 1, "{}", "tests pass", at(10)),
        ],
        "work_actions (action_id, work_id, action, reserved_at, settled_at, outcome, result)": [
            (
                f"wc-review:{WORK}:first:{PULL}", WORK, "wc_review", at(11), at(14), "done",
                json.dumps({"pull": PULL, "head": HEAD, "verdict": "pass"}),
            ),
            (
                f"wc-merge:{PULL}@{HEAD}>master:r1", WORK, "wc_merge", at(15), at(16), "done",
                json.dumps({"pull": PULL, "head": HEAD, "target": "master", "sha": "b" * 40}),
            ),
            (
                f"wc-msg:{WORK}:live-check:1ff9", WORK, "wc_deliver", at(16), at(16), "done",
                json.dumps({"chat_id": "c1", "phase": "new"}),
            ),
            (
                f"wc-msg:{WORK}:comment:501", WORK, "wc_deliver", at(17), at(17), "done",
                json.dumps({"chat_id": "c1", "observation_at": 1}),
            ),
            # Bookkeeping the timeline leaves out.
            (f"wc-close:{WORK}:1", WORK, "wc_close", at(31), at(31), "done", "{}"),
        ],
        "work_metadata (work_id, live_check_result, live_check_note, live_check_at)": [
            (WORK, "verified", "works on the phone", at(29)),
        ],
    }  # fmt: skip
    with store._lock:
        for table, values in rows.items():
            marks = ", ".join("?" * len(values[0]))
            store._conn.executemany(f"INSERT INTO {table} VALUES ({marks})", values)
        store._conn.commit()
    # Busy agent shown as "Blocked" (the Controller's needs Ready), then between turns, then
    # review, then the agent again; and the time after completion.
    store.append_work_status_log(
        StatusPoint(WORK, datetime.fromisoformat(at(minute)), section, kind=kind,
                    headline=headline, why=why)
        for minute, section, kind, headline, why in (
            (0, "active", "", "Blocked", {"working_count": 1}),
            (10, "active", "agent_idle", "Waiting for the agent", {}),
            (11, "active", "", "In review", {}),
            (14, "active", "", "Working", {"working_count": 1}),
            (30, "finished", "", "Completed", {}),
        )
    )  # fmt: skip
    for comment_id, chat_id, author, body, minute in (
        (1, "c1", "deck[bot]", "**Design:** two parts", 3),
        (2, "", "deck[bot]", "**Revised design:** one part", 4),
        (3, "", "someone", "Looks good", 20),
    ):
        store.save_chat_note(
            ChatNote(
                REPO, comment_id, chat_id, 5, False, author,
                f"https://github.com/{REPO}/issues/5#issuecomment-{comment_id}",
                body, None, at(minute), at(minute),
            )
        )  # fmt: skip


def test_the_timeline_tells_the_works_life_in_order_and_who_had_it(store):
    _write(store)
    app = SimpleNamespace(state=SimpleNamespace(control_db=store))
    ref = WorkRef(REPO, 5)
    url = f"https://github.com/{REPO}/pull/6"
    card = SimpleNamespace(
        work_id=WORK,
        outputs=(SimpleNamespace(url=url, additions=40, deletions=3, files=2),),
    )
    timeline = work_timeline_of(app, ref, card)

    # A1, A5: every step in time order, with who did it, the PR's size and the review's length.
    told = [(row.event.kind, row.event.who, row.event.label) for row in timeline.rows if row.event]
    assert told == [
        ("start", "deck", "Agent started"),
        ("comment", "agent", "Agent posted its design"),
        ("comment", "reviewer", "Reviewer posted a revised design"),
        ("pr", "agent", "Opened PR #6 · +40/−3 · 2 files"),
        ("ready", "agent", "Ready 1 · #6 @ aaaaaaa"),
        ("review", "reviewer", "Review of #6: pass"),
        ("merge", "deck", "Merged #6 · +40/−3 · 2 files"),
        ("msg", "deck", "Asked the agent to check the merged change live"),
        ("msg", "deck", "Sent a comment to the agent"),
        ("comment", "person", "someone commented"),
        ("live", "agent", "Checked live: verified"),
        ("done", "deck", "Work completed"),
    ]
    assert timeline.rows[0].day and sum(1 for row in timeline.rows if row.day) == 1
    review = next(row.event for row in timeline.rows if row.event and row.event.kind == "review")
    assert review.took == "3 min" and review.link == url and review.tone == "ok"
    # A2: "Blocked" with a busy chat is the agent's time; the bar ends at completion.
    assert dict((who, took) for who, _label, took in timeline.legend) == {
        "agent": "26 min",
        "idle": "1 min",
        "review": "3 min",
    }
    assert timeline.total == "30 min" and timeline.ends.endswith("done")
    assert round(sum(stretch.width for stretch in timeline.bar)) == 100

    # The page draws it, and the status card's Last line is its newest event.
    detail = WorkDetail(card, None, (), timeline=timeline)
    assert detail.last_event.kind == "done"
    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    html = templates.get_template("partials/work_detail.html").render(
        section="timeline", detail=detail, status=None
    )
    assert html.count("data-tl-event=") == len(told) and html.count("tl-ball is-") == 4
    # Shut by default, with the bar and its key in the part that still shows (#6049).
    fold, shown = html.split("<details", 1)[1].split("</summary>", 1)[0].split("<summary>")
    assert 'data-keep-open="work-timeline-events:' in fold and "data-open-by-default" not in fold
    assert " open" not in fold
    assert "data-tl-bar" in shown and "tl-legend" in shown and "data-tl-event" not in shown
    # Live: a new row moves the section's inputs and the page key.
    from agentdeck.web.routes_works import _own_records

    key = _own_records(app, ref)
    before = SECTION_INPUTS["timeline"](detail, None)
    with store._lock:
        store._conn.execute(
            "INSERT INTO work_lifecycle (work_id, event, at, detail) VALUES (?, ?, ?, '{}')",
            (WORK, "reopened", at(40)),
        )
        store._conn.commit()
    assert _own_records(app, ref) != key
    after = WorkDetail(card, None, (), timeline=work_timeline_of(app, ref, card))
    assert SECTION_INPUTS["timeline"](after, None) != before
    # An open Work's bar ends at its last status change, not now, so it holds still.
    assert not after.timeline.ends.endswith("done")


def test_an_unreadable_record_leaves_the_timeline_out(store, monkeypatch):
    """A6: a failed read shows no timeline rather than a Work with nothing in it."""
    app = SimpleNamespace(state=SimpleNamespace(control_db=store))
    card = SimpleNamespace(work_id=WORK, outputs=())
    ref = WorkRef(REPO, 5)
    assert work_timeline_of(app, ref, card) is None  # nothing recorded

    def broken(*_args):
        raise sqlite3.OperationalError("no such table: work_lifecycle")

    monkeypatch.setattr(store, "_query_or_raise", broken)
    assert work_timeline_of(app, ref, card) is None
    assert store.work_timeline_mark(WORK, REPO, 5) is None
    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    html = templates.get_template("partials/work_detail.html").render(
        section="timeline", detail=WorkDetail(card, None, ()), status=None
    )
    assert html.strip() == ""


def test_who_had_it_reads_a_working_chat_before_the_headline():
    party = work_timeline.party
    assert party("active", "", "Blocked", {"working_count": 1}) == "agent"
    assert party("active", "agent_idle", "Waiting for the agent", {}) == "idle"
    assert party("needs_you", "", "Ready for merge", {"working_count": 1}) == "you"
    assert party("active", "controller_unknown", "Unknown", {}) == "unknown"
    assert party("active", "", "In review", {}) == "review"
    assert party("active", "", "Blocked", {}) == "deck"


def _wake(store: Db, message_id: str, chat_id: str, state: str, message: str, when: str) -> None:
    """A wake-on row as ``wake_on`` writes it and the sender settles it (#5950)."""
    with store._lock:
        store._conn.execute(
            "INSERT INTO scheduled_messages (id, chat_id, message, due_at, created_at, state,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (message_id, chat_id, message, when, when, state, when),
        )
        store._conn.commit()


def test_the_timeline_tells_the_agents_test_runs_and_wake_ups(store, tmp_path):
    """#5950: each finished test run of the Work's evidence ledger and each wake-on delivered
    to the Controller's chat is an event, and each new one moves the page key."""
    from agentdeck.run_evidence import RunEvidenceLedger
    from agentdeck.web.routes_works import _own_records

    _write(store)
    with store._lock:  # the Controller's start names its chat, as production's does
        store._conn.execute(
            "UPDATE work_lifecycle SET detail = ? WHERE work_id = ? AND event = 'started'",
            (json.dumps({"session_key": "claude_code:main:s1", "chat_id": "c1"}), WORK),
        )
        store._conn.commit()
    config = SimpleNamespace(jobs=SimpleNamespace(path=tmp_path / "jobs"))
    app = SimpleNamespace(state=SimpleNamespace(control_db=store, config=config))
    ref = WorkRef(REPO, 5)
    card = SimpleNamespace(work_id=WORK, outputs=())
    ledger = RunEvidenceLedger(tmp_path / "jobs" / "run_evidence")
    started = datetime.fromisoformat(at(12)).timestamp()
    ledger.record(
        {
            "id": "j1", "purpose": "verification", "work_id": WORK, "state": "done",
            "result_class": "success", "exit_code": 0, "submitted_at": started,
            "finished_at": started + 125, "command": ["uv", "run", "pytest", "-q"],
            "tested_workspace": {"head": HEAD, "repository": REPO},
        }
    )  # fmt: skip
    _wake(
        store, "wake-on:1", "c1", "delivered",
        "Routine notice: do what it asks.\n\nAgentDeck wake-on: it is time to check on"
        " staging lease frees, as you asked. Look at it once now.", at(18),
    )  # fmt: skip
    # Not this Work's: another chat's wake-on, one never delivered, and a plain message.
    _wake(store, "wake-on:2", "c9", "delivered", "AgentDeck wake-on: other", at(19))
    _wake(store, "wake-on:3", "c1", "failed", "AgentDeck wake-on: lost", at(19))
    _wake(store, "msg-1", "c1", "delivered", "hello", at(19))

    timeline = work_timeline_of(app, ref, card)
    told = {row.event.kind: row.event for row in timeline.rows if row.event}
    test, wake = told["test"], told["wake"]
    assert (test.label, test.who, test.took, test.tone) == (
        "Tests passed on aaaaaaa", "agent", "2 min", "ok",
    )  # fmt: skip
    assert test.detail == "uv run pytest -q"
    assert wake.label == "Woke: it is time to check on staging lease frees, as you asked"
    assert wake.detail == "Look at it once now."
    assert sum(1 for row in timeline.rows if row.event and row.event.kind == "wake") == 1
    kinds = [row.event.kind for row in timeline.rows if row.event]
    assert kinds.index("ready") < kinds.index("test") < kinds.index("wake") < kinds.index("done")

    # Live: a new run and a new wake-up each move the page key and the section's inputs.
    key = _own_records(app, ref)
    ledger.record(
        {
            "id": "j2", "purpose": "verification", "work_id": WORK, "state": "failed",
            "result_class": "failure", "submitted_at": started, "finished_at": started + 30,
            "follow_kind": "rerun", "tested_workspaces": [{"head": "c" * 40}],
        }
    )  # fmt: skip
    assert _own_records(app, ref) != key
    rerun = [row.event for row in work_timeline_of(app, ref, card).rows if row.event]
    assert any(
        e.label == "Failing tests rerun failed on ccccccc" and e.tone == "bad" for e in rerun
    )
    key = _own_records(app, ref)
    _wake(store, "wake-on:4", "c1", "delivered", "AgentDeck wake-on: merged as abc.", at(25))
    assert _own_records(app, ref) != key
    woke = [row.event.label for row in work_timeline_of(app, ref, card).rows if row.event]
    assert "Woke: merged as abc" in woke


def test_a_run_not_finished_or_unreadable_tells_nothing():
    assert work_timeline._run_event({"id": "j", "state": "running"}) is None
    cancelled = work_timeline._run_event(
        {"state": "cancelled", "result_class": "infrastructure", "finished_at": 1.8e9}
    )
    assert (cancelled.label, cancelled.tone) == ("Tests cancelled", "warn")
    assert work_timeline._wake_event("", "AgentDeck wake-on: x") is None


def test_an_epics_parts_read_their_records_and_join_its_timeline(store):
    """#5958 E1, E2, E4, E5: an epic's parts take their newest record, every pull request they
    linked (the Controller's links and the older merged-pull record) and their merges, starts
    and completions into the epic's timeline."""
    from agentdeck import work_tree

    _write(store)  # part #5: started, PR #6 linked and merged, completed.
    old = f"github_issue:{REPO}#7"
    with store._lock:
        store._conn.execute(
            "INSERT INTO work_merged_pulls (work_id, pull, base, merged_at) VALUES (?, ?, ?, ?)",
            (old, f"{REPO}#8", "master", at(40)),
        )
        store._conn.execute(
            "INSERT INTO work_pull_links (work_id, pull, target, event, at)"
            " VALUES (?, ?, 'master', 'remove', ?)",
            (WORK, f"{REPO}#9", at(1)),
        )
        store._conn.commit()
    parts = [(WORK, REPO, 5), (old, REPO, 7), (f"github_issue:{REPO}#10", REPO, 10)]
    rows = store.epic_part_rows(parts)
    assert sorted((r[0], r[1], r[3]) for r in rows["pulls"]) == [
        (WORK, PULL, 0), (old, f"{REPO}#8", 1),
    ]  # fmt: skip
    home = WorkRef(REPO, 1)
    refs = [WorkRef(REPO, n) for n in (5, 7, 10)]
    children = [
        work_tree.tree_line(ref, home, title=f"Part {ref.number}", state=state, row=None, href="#")
        for ref, state in zip(refs, ("closed", "closed", "open"), strict=True)
    ]
    sizes = {PULL.lower(): (40, 3, 2), f"{REPO}#8": None}
    states = {PULL.lower(): ("open", "master")}
    found, events = work_tree.with_parts(children, refs, rows, sizes, states)
    by = {child.label: child for child in found}
    # E2: a known size, an uncached one says nothing, and a part with no pull request none.
    assert by["#5"].size == (40, 3, 2) and by["#5"].pulls == 1
    assert by["#7"].size is None and by["#7"].pulls == 1
    assert by["#10"].size is None and by["#10"].pulls == 0
    # #7054: the deck's own merge record outranks an older cached state.
    assert by["#5"].stage == by["#7"].stage == "merged" and not by["#10"].stage
    linked = {"pulls": [(WORK, PULL, at(1), 0), (WORK, f"{REPO}#9", at(1), 0)]}
    for known, said in (
        (("open", "open"), "PR open"), (("merged", "open"), "1 of 2 merged"),
        (("merged", "merged"), "merged"), (("merged", "closed"), "merged"),
        (("closed", "closed"), "PR closed"), (("merged", ""), ""),
    ):  # fmt: skip
        states = {pull: (state, "master")
                  for pull, state in zip((PULL.lower(), f"{REPO}#9"), known, strict=True)}
        part = work_tree.with_parts(children, refs, linked, {}, states)[0][0]
        assert part.stage == said
        # A part with a front-page row keeps what that row says (#7063).
        rowed = [replace(child, stage="no new PR") for child in children]
        assert work_tree.with_parts(rowed, refs, linked, {}, states)[0][0].stage == "no new PR"
    # E1: each part's newest record: #7's old merge, #5's issue comment at 09:20.
    assert by["#7"].last == datetime.fromisoformat(at(40))
    assert by["#5"].last == datetime.fromisoformat(at(30)) and by["#10"].last is None
    tree = work_tree.WorkTree(children=found, counts=(2, 3), events=events)
    assert [child.label for child in tree.line.listed] == ["#10", "#7", "#5"]
    # E4: the parts' merges, start and completion, marked with each part's number.
    told = sorted((e.at.minute, e.label) for e in events)
    assert told == [
        (0, "#5 started"), (16, "#5 merged #6 · +40/−3"), (30, "#5 done"), (40, "#7 merged #8"),
    ]  # fmt: skip
    timeline = work_timeline.build({}, extra=events)
    assert [row.event.label for row in timeline.rows if row.event][-1] == "#7 merged #8"
    # The status card's Last line stays the epic's own newest note, not a part's event.
    from agentdeck.web.work_view import WorkDetail

    own = work_timeline.Event(datetime.fromisoformat(at(20)), "comment", "Agent commented", "agent")
    mixed = work_timeline.build({}, extra=[*events, own])
    detail = WorkDetail(SimpleNamespace(), None, (), (), tree=tree, timeline=mixed)
    assert detail.last_event == own
    # E5: an unreadable read leaves the parts as GitHub listed them.
    assert work_tree.with_parts(children, refs, None, {}, {}) == (tuple(children), ())
    from agentdeck.web import work_view

    times = work_view.StepTimes()
    issues = SimpleNamespace(cached_pulls=lambda refs: {})
    app = SimpleNamespace(state=SimpleNamespace(control_db=store, issues=issues))
    work_view._epic_parts(app, children, times)
    assert "epic.sql=" in times.summary() and "epic.cache=" in times.summary()

    broken = SimpleNamespace(epic_part_rows=lambda parts: (_ for _ in ()).throw(sqlite3.Error()))
    app = SimpleNamespace(state=SimpleNamespace(control_db=broken))
    assert work_view._epic_parts(app, children) == (tuple(children), ())
