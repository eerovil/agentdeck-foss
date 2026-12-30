"""One rule for which job (Work) an agent's report is for (#6734, acceptance A1-A10).

A11, the test job, is in ``test_run_verification``.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest
from chat_rows import continue_chat, give_chats
from httpx import ASGITransport, AsyncClient

from agentdeck import deck_bug
from agentdeck.app import create_app
from agentdeck.chat_jobs import NoJob, NotCertain, choose_job
from agentdeck.config import AccountConfig, AppConfig, HistoryConfig, RestartNudgeConfig
from agentdeck.models import IssueRef, Session, SessionStatus
from agentdeck.web import routes_controller
from agentdeck.work_controller.controller import Controller, Refused
from agentdeck.work_controller.store import WorkStore

OLD = "claude_code:main:leg-one"
NEW = "claude_code:alt:leg-two"
ONE, TWO, THREE = (f"github_issue:example/widgets#{n}" for n in (1, 2, 3))

#: Every report with a body, as an agent sends it: method, path, body.
REPORTS = {
    "summary": ("PUT", "work-resolution", {"problem": "It broke."}),
    "live check": ("PUT", "live-check", {"result": "verified", "note": "seen"}),
    "steps": ("PUT", "person-steps", {"steps": ["Press it."]}),
    "title": ("PUT", "work-title", {"title": "Fix it"}),
    "pull": ("POST", "pull-requests", {"pull_request": "example/widgets#50"}),
    "fault": ("POST", "deck-bug", {"topic": "a_topic", "expected": "one", "observed": "two"}),
}


def _issue(work_id: str) -> IssueRef:
    return IssueRef.parse(work_id.removeprefix("github_issue:"))


@pytest.fixture
def app(tmp_path, monkeypatch):
    """A deck with one chat the collector has not read yet, known by its token."""
    app = create_app(
        AppConfig(
            history=HistoryConfig(db_path=str(tmp_path / "deck.db")),
            restart_nudge=RestartNudgeConfig(file=str(tmp_path / "nudge.json")),
            accounts=[
                AccountConfig(provider="claude_code", label=x, config_dir=str(tmp_path / x))
                for x in ("main", "alt")
            ],
        )
    )
    app.state.app_state.bind_session_token("tok", OLD)
    app.state.deck_bug_limiter = object()
    app.state.faults = []
    monkeypatch.setattr(
        deck_bug, "report", lambda *_a, **kw: app.state.faults.append(kw["work_id"]) or {}
    )
    return app


async def _send(app, report: str, key: str = OLD, **more):
    method, path, body = REPORTS[report]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        return await client.request(method, f"/api/sessions/{key}/{path}", json=body | more)


def _saved(app, report: str) -> list[str]:
    """The Works this report is stored under."""
    db = app.state.control_db
    works = (ONE, TWO, THREE)
    if report == "summary":
        return [w for w in works if db.work_resolution(w)]
    if report == "live check":
        return [w for w in works if db.work_live_check(w)]
    if report == "steps":
        return sorted(db.person_steps())
    if report == "title":
        return sorted(db.work_agent_titles())
    if report == "pull":
        state = app.state.app_state
        return [ref.work_id for key in (OLD, NEW) for ref in state.pull_requests_for(key)]
    return app.state.faults


@pytest.mark.parametrize("report", REPORTS)
async def test_a_report_goes_to_its_chats_one_job_and_is_refused_when_not_certain(app, report):
    """A1, A2, A3, A4 and A10, for every report."""
    state = app.state.app_state
    # An old run link is no job (A3).
    state.budget_db.bind_session_run(OLD, THREE, "run-1")
    alone = await _send(app, report)
    if report == "pull":
        assert (alone.status_code, _saved(app, report)) == (200, [""])
        state.remove_pull_request(OLD, state.pull_requests_for(OLD)[0])
    else:
        assert alone.status_code == 409 and "not part of any Work" in alone.text
        assert _saved(app, report) == []

    # A second job: neither is guessed, both are listed, and a third is refused (A2, A10).
    state.add_issue(OLD, _issue(ONE))
    state.add_issue(OLD, _issue(TWO))
    several = await _send(app, report)
    assert several.status_code == 409 and ONE in several.text and TWO in several.text
    stranger = await _send(app, report, work_id=THREE)
    assert stranger.status_code == 409 and THREE in stranger.text
    assert _saved(app, report) == []
    named = await _send(app, report, work_id="example/Widgets#2")
    assert named.status_code == 200, named.text
    assert _saved(app, report) == [TWO]

    # One job left, though not the old run link's: it needs no name (A1, A4).
    state.remove_issue(OLD, _issue(ONE))
    more = {"pull_request": "example/widgets#51"} if report == "pull" else {}
    if report == "fault" or report == "pull":
        app.state.faults.clear()
        for ref in state.pull_requests_for(OLD):
            state.remove_pull_request(OLD, ref)
    one = await _send(app, report, **more)
    assert one.status_code == 200, one.text
    assert _saved(app, report) == [TWO]


@pytest.mark.parametrize("report", REPORTS)
async def test_a_failed_read_is_not_a_chat_without_a_job(app, report, monkeypatch):
    """A5, and the secret name's half of A6."""
    state = app.state.app_state
    state.add_issue(OLD, _issue(ONE))

    def broken(*_a, **_kw):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(app.state.control_db, "chat_work_links", broken)
        unread = await _send(app, report)
    assert unread.status_code == 503 and "not part of" not in unread.text
    with monkeypatch.context() as patch:
        patch.setattr(state, "session_key_has_token", broken)
        unread = await _send(app, report)
    assert unread.status_code == 503 and "unknown session" not in unread.text
    assert _saved(app, report) == []
    assert (await _send(app, report)).status_code == 200


async def test_a_key_the_deck_never_gave_out_is_unknown(app):
    """A6: an unread chat is taken by its token alone."""
    for report in REPORTS:
        answer = await _send(app, report, key="claude_code:main:stranger")
        assert answer.status_code == 404, report


@pytest.mark.parametrize("report", ["summary", "live check", "steps", "title", "fault"])
async def test_a_chat_that_moved_account_keeps_its_job_under_both_keys(app, report, tmp_path):
    """A7."""
    state = app.state.app_state
    state.add_issue(OLD, _issue(ONE))
    give_chats(app.state.control_db, (OLD,))
    continue_chat(app.state.control_db, OLD, NEW)
    state.update_session(
        Session(
            key=NEW,
            account_key="claude_code:alt",
            session_id="leg-two",
            status=SessionStatus.IDLE,
            title="Moved",
            cwd=tmp_path,
        )
    )
    for key in (OLD, NEW):
        answer = await _send(app, report, key=key)
        assert answer.status_code == 200, answer.text
    assert set(_saved(app, report)) == {ONE}


async def test_a_started_job_counts_as_the_chats_own_for_reports(app):
    WorkStore(app.state.config.history.db_path).record_started(ONE, "a1", OLD)
    assert (await _send(app, "summary")).status_code == 200
    app.state.app_state.add_issue(OLD, _issue(TWO))
    assert (await _send(app, "live check")).status_code == 409
    assert (_saved(app, "summary"), _saved(app, "live check")) == ([ONE], [])


# --- hand-overs, which job control settles ----------------------------------------------------


def _controller(app):
    """The real job control over the deck's own records, up to the Work it settles on."""
    controller = object.__new__(Controller)
    controller.store = WorkStore(app.state.config.history.db_path)
    controller.repos = {"example/widgets": SimpleNamespace(repository="example/widgets")}
    return controller


async def test_a_hand_over_is_for_a_job_the_deck_started_in_the_chat(app):
    """A8, A9 and the hand-over half of A3 and A5."""
    controller = _controller(app)
    with pytest.raises(Refused, match="not the main chat of a Work"):
        controller._work_of_chat(OLD)
    controller.store.record_started(ONE, "a1", OLD)
    app.state.app_state.add_issue(OLD, _issue(TWO))
    assert controller._work_of_chat(OLD)[0] == ONE
    with pytest.raises(Refused, match="not part of .*#2"):
        controller._work_of_chat(OLD, named=TWO)

    controller.store.record_started(THREE, "a3", OLD)
    with pytest.raises(Refused) as several:
        controller._work_of_chat(OLD)
    assert ONE in str(several.value) and THREE in str(several.value)
    assert controller._work_of_chat(OLD, named="example/widgets#1")[0] == ONE

    def broken(*_a):
        raise sqlite3.OperationalError("disk I/O error")

    controller.store.works_of_session = broken
    with pytest.raises(LookupError, match="nothing was done"):
        controller._work_of_chat(OLD)


@pytest.mark.parametrize(
    "method, path, body, command",
    [
        ("POST", "work/pull-requests", {"attach": "example/widgets#50"}, "attach_pull"),
        ("POST", "work/pull-requests", {"title": "Widgets"}, "create_pull"),
        ("DELETE", "work/pull-requests?pull=example/widgets%2350", None, "remove_pull"),
        ("POST", "pre-review-done", {"pulls": {}}, "ready"),
        ("POST", "review-request", {"command_id": "c"}, "review_request"),
        ("POST", "design-review", {"command_id": "c"}, "design_review"),
    ],
)
async def test_a_hand_over_passes_the_name_on_and_only_when_given(
    app, monkeypatch, method, path, body, command
):
    """The name reaches job control; without one the call is what an older one takes (A5, A9)."""
    asked = []

    class Link:
        async def call(self, _service, name, _args, kwargs):
            asked.append((name, kwargs.get("work_id", "none sent")))
            raise RuntimeError("it could not look up this chat's Works")

    monkeypatch.setattr(routes_controller, "_link", lambda _request: Link())
    base = f"/api/sessions/{OLD}/{path}"
    named = base + ("&" if "?" in base else "?") + "work_id=example/widgets%231"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        for url in (base, named):
            answer = await client.request(method, url, json=body)
            assert answer.status_code == 503 and "could not look up" in answer.text, answer.text
        if body is not None:
            await client.request(method, base, json=body | {"work_id": ONE})
    names = ["none sent", "example/widgets#1"] + ([ONE] if body is not None else [])
    assert asked == [(command, name) for name in names]


def test_the_rule_reads_one_job_by_any_spelling():
    assert choose_job([ONE, ONE]) == ONE
    assert choose_job([ONE, TWO], " Example/widgets#2 ") == TWO
    with pytest.raises(NoJob):
        choose_job([])
    for jobs, named in (([ONE, TWO], ""), ([ONE], TWO), ([], ONE), ([ONE], "not a job")):
        with pytest.raises(NotCertain):
            choose_job(jobs, named)
