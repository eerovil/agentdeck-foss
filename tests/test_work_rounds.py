"""Rounds of a reopened Work (#4585): the stored round, its rules and the facts split."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agentdeck import round_checks, work_published, work_rounds
from agentdeck.db import Db, WorkRound
from agentdeck.round_checks import FILED_DELAY_S, REREAD_S, RoundChecks
from agentdeck.webhook_tailer import Delivery
from agentdeck.work import WorkRef
from agentdeck.work_facts import Registration, pull_state, work_facts
from agentdeck.work_router import WorkRouterService

WORK = "github_issue:eerovil/agentdeck#7"
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
PULL = "eerovil/agentdeck#9"
OTHER = "eerovil/agentdeck#12"
WORK_2 = "github_issue:eerovil/agentdeck#8"


# --- the stored round ---


def test_a_round_joins_its_earlier_pull_requests_and_ages_only_when_they_grow(tmp_path):
    db = Db(tmp_path / "control.db")
    assert db.load_work_rounds() == {}
    assert db.start_work_round(WORK, ["Eerovil/Agentdeck#9"], work_rounds.REOPENED)
    first = db.load_work_rounds()[WORK]
    assert first.earlier == {"eerovil/agentdeck#9"}
    # A redelivered reopen, or a second message, adds nothing: the round keeps its start.
    assert not db.start_work_round(WORK, ["eerovil/agentdeck#9"], work_rounds.FOLLOW_UP)
    assert not db.start_work_round(WORK, [], work_rounds.FOLLOW_UP)
    assert db.load_work_rounds()[WORK] == first
    # The other writer's set is joined to the stored one, never put in its place.
    assert db.start_work_round(WORK, ["eerovil/agentdeck#12"], work_rounds.FOLLOW_UP)
    second = db.load_work_rounds([WORK])[WORK]
    assert second.earlier == {"eerovil/agentdeck#9", "eerovil/agentdeck#12"}
    assert second.started_at >= first.started_at
    assert db.load_work_rounds(["github_issue:eerovil/agentdeck#8"]) == {}
    assert db.load_work_rounds([]) == {}


def test_an_earlier_rounds_merge_no_longer_counts_its_work_as_done(tmp_path):
    """#4398's merged blocker counts only in the round it merged in."""
    db = Db(tmp_path / "control.db")
    assert db.note_merged_pull(WORK, "eerovil/agentdeck#9", "master")
    assert WORK in db.load_done_blockers()
    db.start_work_round(WORK, ["eerovil/agentdeck#9"], work_rounds.REOPENED)
    assert WORK not in db.load_done_blockers()
    # The new round's own merge counts again.
    assert db.note_merged_pull(WORK, "eerovil/agentdeck#12", "master")
    assert WORK in db.load_done_blockers()
    # An unread rounds table counts every merge, as before rounds, and loses nothing else.
    db.start_work_round(WORK, ["eerovil/agentdeck#12"], work_rounds.FOLLOW_UP)
    assert WORK not in db.load_done_blockers()

    def unread(*args):
        raise OSError("database is locked")

    db.load_work_rounds = unread
    assert WORK in db.load_done_blockers()


def test_a_round_that_cannot_be_read_or_written_starts_nothing():
    class Broken:
        def start_work_round(self, *args):
            raise OSError("database is locked")

        def load_work_rounds(self, *args):
            raise OSError("database is locked")

    assert not work_rounds.start(Broken(), WORK, {PULL: "merged"}, work_rounds.REOPENED)
    assert work_rounds.load(Broken()) == {}
    assert work_rounds.load(None) == {}


# --- a pull request open again comes back (#5300) ---


def test_a_pull_request_leaves_only_the_rounds_the_caller_looked_at(tmp_path):
    db = Db(tmp_path / "control.db")
    for work in (WORK, WORK_2):
        db.start_work_round(work, [PULL, OTHER], work_rounds.REOPENED)
    seen = {work: round_.started_at for work, round_ in db.load_work_rounds().items()}
    # One Work's round is a newer one by now: it is named, and left as it is.
    seen[WORK_2] -= timedelta(seconds=1)
    assert db.drop_from_work_rounds(PULL, seen) == [WORK_2]
    rounds = db.load_work_rounds()
    assert rounds[WORK] == WorkRound(seen[WORK], frozenset({OTHER}))
    assert rounds[WORK_2].earlier == {PULL, OTHER}
    # The last one out leaves a round that still has its start, and a repeat changes nothing.
    assert db.drop_from_work_rounds(OTHER, {WORK: seen[WORK]}) == []
    assert db.drop_from_work_rounds(OTHER, {WORK: seen[WORK]}) == []
    assert db.load_work_rounds()[WORK] == WorkRound(seen[WORK], frozenset())
    assert db.start_work_round(WORK, [PULL], work_rounds.REOPENED)
    db._conn.execute("DROP TABLE work_rounds")  # noqa: SLF001 - a real failure
    with pytest.raises(sqlite3.Error):
        db.drop_from_work_rounds(PULL, seen)


@pytest.fixture
def checks(tmp_path):
    """A router with its checks over a real database and pending file, and a fake GitHub."""
    root = tmp_path / "github-webhooks"
    box = SimpleNamespace(
        now=time.time(), state="OPEN", reads=[], looks=[], during=None, broken=False
    )
    box.db = Db(tmp_path / "control.db")

    async def read(pull):
        box.reads.append(pull)
        if box.during is not None:
            during, box.during = box.during, None
            during()
        return box.state

    async def evaluate(work_id):
        if box.broken:
            raise OSError("release store unread")
        # The release must already see the pull request in the round it looks at.
        box.looks.append((work_id, PULL in box.db.load_work_rounds()[work_id].earlier))

    async def start_review(*args, **kwargs):
        return None

    box.service = WorkRouterService(
        root,
        switched=lambda repository: False,  # no manifest declares the repository
        owner_of_issue=lambda repository, number: None,
        owner_of_pull=lambda repository, number: None,
        schedule=lambda message: message,
        start_review=start_review,
        clock=lambda: box.now,
        round_checks=RoundChecks(box.db, read, evaluate, lambda: box.now),
    )
    box.key = f"reopened-pull:{PULL}"
    work_published.configure(box.service.pending)

    async def event(action, state="open"):
        await box.service.apply(
            [
                Delivery(
                    delivery_id=action,
                    event="pull_request",
                    stream="Eerovil/AgentDeck",
                    received_at=NOW.isoformat(),
                    headers={},
                    raw_body=json.dumps(
                        {"action": action, "pull_request": {"number": 9, "state": state}}
                    ).encode(),
                    offset=0,
                )
            ]
        )

    async def settle(after=0.0):
        box.now += after
        await box.service.retry_pending()
        if box.service._published_task is not None:  # noqa: SLF001
            await box.service._published_task  # noqa: SLF001

    box.event, box.settle = event, settle
    box.earlier = lambda work=WORK: box.db.load_work_rounds()[work].earlier
    yield box
    work_published.configure(None)


@pytest.mark.parametrize("action", ["reopened", "synchronize"])
async def test_an_event_that_says_open_brings_it_back_in_every_work(checks, action):
    for work in (WORK, WORK_2):
        checks.db.start_work_round(work, [PULL, OTHER], work_rounds.REOPENED)
    started = checks.db.load_work_rounds()[WORK].started_at
    await checks.event(action)
    await checks.event(action)  # delivered twice: still one check
    # A day old is no reason to drop it.
    checks.service.pending.put(checks.key, {"since": 0}, checks.now, at=checks.now)
    await checks.settle()
    assert checks.earlier() == checks.earlier(WORK_2) == {OTHER}
    assert checks.db.load_work_rounds()[WORK].started_at == started
    assert sorted(checks.looks) == [(WORK, False), (WORK_2, False)]
    assert checks.key not in checks.service.pending.entries
    assert "published:eerovil/agentdeck#7" in checks.service.pending.entries
    assert checks.reads == [PULL]


async def test_an_open_event_about_a_current_pull_request_asks_nothing(checks):
    await checks.event("synchronize")
    assert checks.key not in checks.service.pending.entries
    await checks.event("reopened")  # its Work's issue may be reopened a moment later
    assert checks.key in checks.service.pending.entries
    await checks.settle()
    assert checks.key not in checks.service.pending.entries and checks.reads == []


async def test_a_late_event_about_a_merged_or_closed_one_changes_nothing(checks):
    checks.db.start_work_round(WORK, [PULL], work_rounds.REOPENED)
    checks.state = "MERGED"
    await checks.event("reopened")
    await checks.settle()
    assert checks.earlier() == {PULL} and checks.key not in checks.service.pending.entries
    # "Closed" can be GitHub's read running behind its own event: asked once more, no more.
    checks.state = "CLOSED"
    await checks.event("reopened")
    await checks.settle()
    assert checks.key in checks.service.pending.entries
    await checks.settle(REREAD_S)
    assert checks.earlier() == {PULL} and checks.key not in checks.service.pending.entries
    assert len(checks.reads) == 3 and checks.looks == []


async def test_a_round_files_a_closed_one_only_with_a_check(checks):
    """A card or cache that still says closed may file one open on GitHub: it comes back.
    Filed again by a later reopen, it stays while it is closed."""
    outputs = {PULL: "closed", OTHER: "merged"}
    assert work_rounds.start(checks.db, WORK, outputs, work_rounds.FOLLOW_UP)
    assert checks.earlier() == {PULL, OTHER}
    assert f"reopened-pull:{OTHER}" not in checks.service.pending.entries
    checks.now = time.time()
    await checks.settle()  # not at once: GitHub's read may be behind a reopen just before
    assert checks.earlier() == {PULL, OTHER} and checks.key in checks.service.pending.entries
    await checks.settle(FILED_DELAY_S)
    assert checks.earlier() == {OTHER}
    checks.state = "CLOSED"
    assert work_rounds.start(checks.db, WORK, outputs, work_rounds.REOPENED)
    checks.now = time.time()
    await checks.settle()  # not at once: GitHub's read may be behind a reopen just before
    assert checks.earlier() == {PULL, OTHER} and checks.key in checks.service.pending.entries
    await checks.settle(FILED_DELAY_S)
    assert checks.earlier() == {PULL, OTHER} and checks.key not in checks.service.pending.entries
    # With no check recorded it stays in the new round; the merged one is filed all the same.
    work_published.configure(None)
    assert work_rounds.start(checks.db, WORK_2, outputs, work_rounds.REOPENED)
    assert checks.earlier(WORK_2) == {OTHER}


async def test_a_newer_round_begun_during_the_check_is_looked_at_afresh(checks):
    checks.db.start_work_round(WORK, [PULL], work_rounds.REOPENED)

    def closed_and_filed_again():
        checks.db.start_work_round(WORK, [OTHER], work_rounds.REOPENED)

    checks.during = closed_and_filed_again
    await checks.event("reopened")
    await checks.settle()
    assert checks.earlier() == {PULL, OTHER} and checks.looks == []
    checks.state = "CLOSED"
    await checks.settle()
    await checks.settle(REREAD_S)
    assert checks.earlier() == {PULL, OTHER} and checks.key not in checks.service.pending.entries


async def test_a_failure_keeps_the_check_until_all_of_it_is_done(checks):
    checks.db.start_work_round(WORK, [PULL], work_rounds.REOPENED)
    await checks.event("reopened")
    checks.state = ""  # GitHub unreadable
    await checks.settle()
    assert checks.earlier() == {PULL}
    assert checks.service.pending.entries[checks.key]["next_at"] > checks.now
    checks.state, checks.broken = "OPEN", True  # taken out, and the release did not look
    await checks.settle(3600)
    assert checks.earlier() == frozenset() and checks.looks == []
    assert checks.service.pending.entries[checks.key]["works"] == [WORK]
    checks.broken = False
    await checks.settle(3600)
    assert checks.looks == [(WORK, False)]
    assert checks.key not in checks.service.pending.entries


async def test_a_request_during_a_check_outlives_it(checks):
    checks.db.start_work_round(WORK, [PULL], work_rounds.REOPENED)
    checks.during = lambda: round_checks.request_filed(PULL)
    await checks.event("reopened")
    await checks.settle()
    assert checks.earlier() == frozenset() and checks.key in checks.service.pending.entries


async def test_an_unread_rounds_table_stops_the_batch_before_it_is_acted_on(checks):
    checks.db._conn.execute("DROP TABLE work_rounds")  # noqa: SLF001 - a real failure
    with pytest.raises(sqlite3.Error):
        await checks.event("synchronize")


# --- which pull requests a round leaves out ---


def test_only_a_pull_request_the_cache_shows_settled_goes_earlier():
    """An open pull request, or one the deck never resolved, stays in the new round."""
    rows = {
        ("eerovil/agentdeck", 9): {"state": "MERGED"},
        ("eerovil/agentdeck", 10): {"state": "closed"},
        ("eerovil/agentdeck", 11): {"state": "OPEN"},
        ("eerovil/agentdeck", 12): {},
    }
    asked = []

    def cached(refs):
        asked.append(refs)
        return rows

    pulls = [f"eerovil/AgentDeck#{n}" for n in (9, 10, 11, 12, 13)] + ["not a ref"]
    assert work_rounds.settled(pulls, cached, pull_state) == {
        "eerovil/agentdeck#9": "merged",
        "eerovil/agentdeck#10": "closed",
    }
    assert work_rounds.settled([], cached, pull_state) == {} and len(asked) == 1


def test_a_round_filters_pull_requests_by_their_name_or_url():
    round_ = WorkRound(NOW, frozenset({"eerovil/agentdeck#9"}))
    assert work_rounds.current(["eerovil/AgentDeck#9", "eerovil/agentdeck#12"], round_) == (
        "eerovil/agentdeck#12",
    )
    assert work_rounds.current(["eerovil/agentdeck#9"], None) == ("eerovil/agentdeck#9",)
    assert work_rounds.is_earlier("https://github.com/eerovil/agentdeck/pull/9", round_)
    assert not work_rounds.is_earlier("https://github.com/eerovil/agentdeck/pull/90", round_)
    assert not work_rounds.is_earlier("https://github.com/eerovil/agentdeck/pull/9", None)


def test_a_new_round_drops_only_what_the_release_said_about_the_earlier_round():
    """Pinned (#4585): the merge, press and live-check keys lose their earlier pull requests;
    held and unrecorded verdicts, sent messages and the looks' own keys stay, so an older
    pass never merges for want of its hold."""
    assert work_rounds.RELEASE_ROUND_KEYS == {
        "live_check_asked",
        "merged_now",
        "merged_pulls",
        "asked",
        "asked_cleared",
        "press_waits",
        "unlanded",
    }
    old, new = "eerovil/agentdeck#9", "eerovil/agentdeck#12"
    kept = {
        "told": ["k"],
        "light_out": {new: 1},
        "unrecorded": {new: {"head": "abc"}},
        "held_passes": {new: {"head": "abc"}},
        "awaiting_merge": {new: "abc"},
    }
    entry = kept | {
        "merged_now": True,
        "merged_pulls": [old, new],
        "unlanded": {old: "a", new: "b"},
        "live_check_asked": {"at": 1.0, "pulls": [old]},
        "asked": {"at": 1.0, "pulls": {old: {"digest": "d"}}},
        "asked_cleared": {"pull": old},
        "press_waits": True,
    }
    round_ = WorkRound(NOW, frozenset({old}))
    assert work_rounds.drop_release_keys(entry, round_)
    assert entry == kept | {
        "merged_pulls": [new],
        "unlanded": {new: "b"},
        "round_seen": NOW.timestamp(),
    }
    # Once per round: what the release writes in the new round stays.
    entry["merged_now"] = True
    assert not work_rounds.drop_release_keys(entry, round_)
    assert entry["merged_now"] is True
    assert not work_rounds.drop_release_keys({"merged_now": True}, None)
    # A press or an ask that names a current pull request is the new round's own.
    current = {
        "asked": {"at": 1.0, "pulls": {old: {}, new: {}}},
        "press_waits": True,
        "live_check_asked": {"at": 1.0, "pulls": [new]},
        "merged_pulls": [old],
    }
    assert work_rounds.drop_release_keys(current, round_)
    assert set(current) == {"asked", "press_waits", "live_check_asked", "round_seen"}
    # A press from before #3320 kept its pulls at the top.
    assert work_rounds.drop_release_keys(legacy := {"asked": {new: "d"}}, round_)
    assert "asked" in legacy


# --- when a person's message starts a round ---


def _output(state="merged", merged_at=NOW):
    return SimpleNamespace(state=state, settled=state in {"merged", "closed"}, merged_at=merged_at)


@pytest.mark.parametrize(
    ("outputs", "kw", "due"),
    [
        # The round was merged and checked live after: the next message starts a round.
        ([_output()], {}, True),
        ([_output(), _output("closed", None)], {}, True),
        ([_output("closed", None)], {}, False),  # nothing merged
        ([_output(), _output("open", None)], {}, False),  # one still open
        ([_output("", None)], {}, False),  # unknown state
        ([], {}, False),
        ([_output()], {"asked_pending": True}, False),
        ([_output()], {"merged_now": True}, False),
        # The answer to a Waiting-for-a-try belongs to the round it was asked in.
        ([_output()], {"result": "needs_person"}, False),
        ([_output()], {"result": "not_live"}, False),
        ([_output()], {"result": None}, False),
        ([_output()], {"result": "failed"}, True),
        ([_output()], {"result": "nothing_to_check"}, True),
        ([_output()], {"checked_at": None}, False),
        # A result from before the newest merge is about an earlier merge.
        ([_output(), _output(merged_at=NOW + timedelta(hours=2))], {}, False),
        ([_output(merged_at=None)], {}, False),
        # A naive time reads as UTC.
        ([_output(merged_at=NOW.replace(tzinfo=None))], {}, True),
    ],
)
def test_a_message_starts_a_round_only_once_the_round_was_checked_live(outputs, kw, due):
    given = {
        "asked_pending": False,
        "merged_now": False,
        "result": "verified",
        "checked_at": NOW + timedelta(hours=1),
    } | kw
    assert work_rounds.follow_up_due(outputs, **given) is due


# --- the facts ---


def test_a_rounds_earlier_pull_requests_leave_the_works_outputs():
    ref = WorkRef("eerovil/agentdeck", 7)
    old = "https://github.com/eerovil/agentdeck/pull/9"
    new = "https://github.com/eerovil/agentdeck/pull/12"
    rows = {
        old: {"state": "MERGED", "mergedAt": "2026-11-01T10:00:00Z"},
        new: {"state": "OPEN", "headRefOid": "abc"},
    }
    registered = (Registration(old, True), Registration(new, True))
    round_ = WorkRound(NOW, frozenset({"eerovil/agentdeck#9"}))
    facts = work_facts(ref, rows=rows, registered=registered, round_=round_)
    assert [output.number for output in facts.outputs] == [12]
    assert [output.number for output in facts.earlier_outputs] == [9]
    assert facts.earlier_outputs[0].merged_at == datetime(2026, 11, 1, 10, tzinfo=UTC)
    assert facts.round_started_at == NOW
    plain = work_facts(ref, rows=rows, registered=registered)
    assert [output.number for output in plain.outputs] == [9, 12]
    assert plain.earlier_outputs == () and plain.round_started_at is None


# --- what the Work page reads as the current round's ---


def test_an_earlier_rounds_live_check_ask_and_receipt_are_not_this_rounds():
    from agentdeck.web.work_view import _live_state, _this_round

    asked = {"live_check_asked": {"at": (NOW - timedelta(days=2)).timestamp()}}
    check = SimpleNamespace(result="verified", line="ok", checked_at=NOW - timedelta(days=1))
    app = SimpleNamespace(
        state=SimpleNamespace(
            work_release=SimpleNamespace(store=SimpleNamespace(get=lambda work_id: asked)),
            control_db=SimpleNamespace(work_live_check=lambda work_id: check),
        )
    )
    assert _live_state(app, WORK).result == "verified"
    assert _live_state(app, WORK, NOW).result == "" and not _live_state(app, WORK, NOW).pending
    # The round's own ask is pending: the earlier check does not answer it.
    asked["live_check_asked"]["at"] = (NOW + timedelta(minutes=1)).timestamp()
    assert _live_state(app, WORK, NOW).pending
    press = SimpleNamespace(reserved_at=(NOW - timedelta(hours=1)).isoformat())
    assert _this_round(press, None) is press
    assert _this_round(press, NOW) is None
    assert _this_round(SimpleNamespace(reserved_at=NOW.isoformat()), NOW) is not None


def test_a_run_that_tested_only_earlier_heads_is_not_the_rounds_verification():
    from agentdeck.work_overview import _this_round_runs
    from agentdeck.work_workspace import RunVerification

    def run(job_id, *heads):
        tested = tuple(("eerovil/agentdeck", SimpleNamespace(head=head)) for head in heads)
        return RunVerification(job_id, "run", "done", True, tested)

    earlier = (SimpleNamespace(head="a" * 40),)
    old, new, both = run("old", "a" * 12), run("new", "b" * 40), run("both", "a" * 40, "c" * 40)
    assert _this_round_runs([old, new, both], earlier) == [new, both]
    assert _this_round_runs([old], ()) == [old]


def test_an_earlier_rounds_pre_review_hold_is_no_wait_of_this_one(tmp_path, monkeypatch):
    from agentdeck import work_router
    from agentdeck.web.work_view import _pre_review_waits

    db = Db(tmp_path / "control.db")
    pulls = ("eerovil/agentdeck#9", "eerovil/agentdeck#12")
    monkeypatch.setattr(work_router, "work_pulls", lambda state, work_id, projection: pulls)
    app = SimpleNamespace(
        state=SimpleNamespace(
            control_db=db, work_router=SimpleNamespace(pre_review_held=lambda pull: True)
        )
    )
    assert "#9, eerovil/agentdeck#12" in _pre_review_waits(app, None, WORK)
    db.start_work_round(WORK, ["eerovil/agentdeck#9"], work_rounds.REOPENED)
    assert "on eerovil/agentdeck#12." in _pre_review_waits(app, None, WORK)
    assert "#9" not in _pre_review_waits(app, None, WORK)
    # #5184: a pull request turned back to draft waits on no checklist on the page either.
    assert _pre_review_waits(app, None, WORK, drafts=["eerovil/AgentDeck#12"]) == ""
    # The Work's design review asked and unanswered holds it instead (#4781).
    import json
    import time

    ledger = tmp_path / "ledger.json"
    issue = WORK.removeprefix("github_issue:")
    line = {"pull": f"design:{issue}", "head": "comment-5", "started": time.time()}
    ledger.write_text(json.dumps([line]))
    app.state.config = SimpleNamespace(
        github_webhook=SimpleNamespace(path=tmp_path / "streams"),
        review=SimpleNamespace(ledger_path=ledger),
    )
    assert "#12 waits on the Work's design review" in _pre_review_waits(app, None, WORK)
