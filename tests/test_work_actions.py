"""The one Work action route and its controls (#2237, #2324, #2419).

Merge is the deck's own release of a Work it runs (#2895); the Poller's board commands were
retired with its cards (#3025). Every write (Merge, Close issue, a review) runs only
while the Work's operator attention still offers it, and every press is reserved under its
client action id before its one external write: a replay answers with what that press did, a
second press inside the window is refused unless the first is known to have failed, and a
write with no answer either way is never made again by the deck.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_work_attention import ORG, PR, PRESS, WORK, _ask, _row
from test_work_attention import _work as _work_of

from agentdeck import gh_cli
from agentdeck.config import WorkControllerConfig
from agentdeck.db import Db
from agentdeck.work_actions import (
    RECENT_ACTION_S,
    RETIRED_ACTIONS,
    WRITES,
    Refused,
    WorkActionPress,
    buttons,
    plan,
    recent_press,
)
from agentdeck.work_attention import WORK_ERROR, OperatorAttention, operator_attention
from agentdeck.work_controller.view import (
    COLD,
    NOT_RUN,
    Blocker,
    ControllerView,
    unknown,
)
from agentdeck.work_overview import work_href
from agentdeck.work_story import work_status

ISSUE = f"{ORG}/agentdeck#5"


def _idle(**extra):
    """A Work with its pull request open that waits on nobody."""
    return _work_of(**extra)


def _ready(**extra):
    """A Controller Work waiting on the owner's Merge press of Ready 3 (#5826)."""
    return _work_of(blockers=(PRESS,), ready=3, **extra)


def _unstarted(**extra):
    """An open issue no agent works on (#3558): Start agent, or Close issue (#3562)."""
    return replace(_work_of(**extra), start_label="agent")


def _planned(work, action: str):
    return plan(action, work, operator_attention(work, work_status(work)))


# --- what each action does ----------------------------------------------------------------------

def test_close_makes_one_fixed_write_on_the_source_issue():
    step = _planned(_unstarted(), "close")

    assert (step.kind, step.issue, step.body) == ("close", ISSUE, "completed")


def test_merge_is_a_confirmed_form():
    """#2324: Merge no longer hands `/merge` to GitHub; it is one press, and it asks first."""
    work = _ready()
    attention = operator_attention(work, work_status(work))

    (control,) = [button for button in buttons(work, attention) if button.action == "merge"]

    assert (control.href, control.route, control.confirmed) == ("", "action", "3")
    assert control.confirm.startswith("Merge this Work?")


def test_the_writes():
    assert WRITES == {"close", "merge", "start", "start_again"}


@pytest.mark.parametrize(
    ("work", "action", "status"),
    [
        (_ready, "close", 409),
        (_ready, "rm -rf", 422),  # a link or unknown id is not a write
        (_ready, "pause", 422),  # removed (#5707), as a page open since before may ask
        (_ready, "resume", 422),
    ],
    ids=["close-not-offered", "garbage", "pause", "resume"],
)
def test_an_action_the_work_does_not_offer_now_is_refused(work, action, status):
    with pytest.raises(Refused) as refused:
        _planned(work(), action)

    assert refused.value.status == status


def test_a_work_that_needs_nobody_offers_nothing():
    work = _idle()

    assert operator_attention(work, work_status(work)) is None
    for action in WRITES:
        with pytest.raises(Refused):
            plan(action, work, None)


def test_the_row_and_the_page_offer_the_same_controls():
    work = _ready()
    attention = operator_attention(work, work_status(work))

    row = buttons(work, attention)
    page = buttons(work, attention, page=True)

    assert [b.action for b in row] == ["merge", "open"]
    # Open would only open the Work page, so the page itself does not offer it (#5899).
    assert [b.action for b in page] == ["merge"]
    parked, attention = _idle(), OperatorAttention(WORK_ERROR, "", ("inspect",))
    assert [b.action for b in buttons(parked, attention)] == ["inspect"]
    # Inspect opens the Work page, so the Work page itself does not offer it.
    assert buttons(parked, attention, page=True) == ()
    merge = _ready()
    control, *_rest = buttons(merge, operator_attention(merge, work_status(merge)))
    assert control.action == "merge" and control.href == ""


def _press(action="close", *, ago_s=0.0, outcome="done") -> WorkActionPress:
    at = (datetime.now(UTC) - timedelta(seconds=ago_s)).isoformat()
    return WorkActionPress("a" * 12, WORK.work_id, action, at, outcome=outcome)


def test_a_recent_press_holds_its_action_unless_it_is_known_to_have_failed():
    assert recent_press((_press(),), "close") is not None
    assert recent_press((_press(outcome=None),), "close") is not None  # may have landed
    assert recent_press((_press(outcome="failed"),), "close") is None
    assert recent_press((_press(ago_s=RECENT_ACTION_S + 1),), "close") is None
    assert recent_press((_press("chatgpt_review"),), "close") is None
    # A press made before its button was removed still reads in words (#5707).
    assert [_press(old).label for old in ("pause", "resume")] == ["Pause", "Resume"]


# --- the deck's Merge presses (#2396) -------------------------------------------------------------


# --- the route -----------------------------------------------------------------------------------


class _Gh:
    """``gh_cli.run_once`` as the route calls it, answering from a script."""

    def __init__(self, *answers):
        self.calls: list[tuple[list[str], bytes | None, dict | None]] = []
        self.answers = list(answers) or [(0, b"https://github.com/c/1", b"")]

    async def __call__(self, argv, *, timeout, stdin=None, repo=None, owner=None):
        self.calls.append((list(argv), stdin, repo))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _route_app(tmp_path, monkeypatch, make=_ready, *, gh: _Gh | None = None, **extra):
    from test_web import _app_with_state

    from agentdeck.web import routes_works
    from agentdeck.web.work_view import WorkDetail

    app = _app_with_state(tmp_path)
    work = make(**extra)
    holder = {"card": work}

    async def detail(_app, ref, **_kw):
        assert ref == WORK
        return WorkDetail(card=holder["card"], workspace=None, chats=())

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    monkeypatch.setattr(routes_works.shutil, "which", lambda name: "/usr/bin/gh")
    gh = gh or _Gh()
    monkeypatch.setattr(gh_cli, "run_once", gh)
    return app, gh, holder


def _client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


URL = work_href(WORK.work_id) + "/action"


def _post(client, action, action_id="press-0001", confirmed="", **headers):
    data = {"action": action, "client_action_id": action_id}
    if confirmed:
        data["confirmed"] = confirmed
    return client.post(URL, data=data, headers=headers)


def _closable_app(tmp_path, monkeypatch, **kwargs):
    return _route_app(tmp_path, monkeypatch, _unstarted, **kwargs)


@pytest.mark.parametrize("action", sorted(RETIRED_ACTIONS))
def test_a_retired_press_is_refused_before_its_reservation(tmp_path, monkeypatch, action):
    """#5829 P0-02: the Work controller that ran these presses is gone, so a stale control or
    a replayed press records and sends nothing: Merge, still a Work action, answers
    unavailable; the rest are no Work action any more (#5826)."""
    app, gh, _ = _route_app(tmp_path, monkeypatch, _ready)

    response = _post(_client(app), action, confirmed="yes")

    if action in WRITES:
        assert response.status_code == 503 and "Work automation is unavailable" in response.text
    else:
        assert response.status_code == 422 and "not a Work action" in response.text
    assert gh.calls == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()
    assert app.state.control_db.work_action("press-0001") is None


@pytest.mark.parametrize(
    ("answer", "status", "text", "ready"),
    [
        ({"already": False}, 200, "Merge pressed", "3"),
        ({"already": True}, 200, "already pressed", "3"),
        (409, 409, "not reported Ready", "3"),
        # The services process may have recorded it: never "not recorded" (#5826).
        (504, 202, "may have been recorded", "3"),
        # A page that showed no Ready sends nothing to the Controller (#5826).
        ({"already": False}, 409, "names no Ready", ""),
    ],
)
def test_merge_on_a_controller_work_is_the_owners_press_to_the_controller(
    tmp_path, monkeypatch, answer, status, text, ready
):
    """#5825: on a Work the Controller runs, Merge is the owner's press it records; the deck's
    own press record and GitHub stay untouched."""
    from fastapi import HTTPException

    from agentdeck.web import routes_controller
    from agentdeck.work_controller.store import WorkStore

    app, gh, _ = _route_app(tmp_path, monkeypatch, _ready)
    store = WorkStore(app.state.config.history.db_path)
    with store._tx() as c:
        c.execute(
            "INSERT INTO work_lifecycle(work_id, event, at, detail)"
            " VALUES (?, 'started', '', '{}')",
            (WORK.work_id,),
        )
    calls = []

    async def call(_request, method, **kwargs):
        calls.append((method, kwargs))
        if answer == 409:
            raise HTTPException(status_code=409, detail="the agent has not reported Ready yet")
        if isinstance(answer, int):
            raise HTTPException(status_code=answer, detail="no answer in time")
        return answer

    monkeypatch.setattr(routes_controller, "controller_call", call)

    response = _post(_client(app), "merge", confirmed=ready)

    assert response.status_code == status and text in response.text
    sent = [("press_merge", {"work_id": WORK.work_id, "ready_seq": 3})]
    assert calls == (sent if ready else [])
    assert gh.calls == []
    # Recorded under the press's own id (#5826): uncertain stays unsettled.
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    assert press.outcome == {200: "done", 409: "failed", 202: None}[status]

    # A replay of the same press answers with what it did and asks the Controller nothing,
    # even once the page's Ready is gone.
    again = _post(_client(app), "merge", confirmed="")
    assert again.status_code == status and calls == (sent if ready else [])
    assert len(app.state.control_db.load_work_actions(WORK.work_id)) == 1


@pytest.mark.parametrize(
    ("answer", "status", "text", "outcome"),
    [
        ({"again": True}, 200, "trying the start again", "done"),
        (409, 409, "not a refused one", "failed"),
        (504, 202, "is-uncertain", None),
    ],
)
def test_6887_try_the_start_again_goes_to_the_controller_once(
    tmp_path, monkeypatch, answer, status, text, outcome
):
    from fastapi import HTTPException

    from agentdeck.web import routes_controller

    app, gh, _ = _route_app(tmp_path, monkeypatch, _ready)
    calls = []

    async def call(_request, method, **kwargs):
        calls.append((method, kwargs))
        if isinstance(answer, int):
            raise HTTPException(status_code=answer, detail="its start is not a refused one")
        return answer

    monkeypatch.setattr(routes_controller, "controller_call", call)
    for _ in range(2):  # a replay of the press asks nothing again
        response = _post(_client(app), "start_again")
        assert response.status_code == status and text in response.text
    assert calls == [("start_again", {"work_id": WORK.work_id})] and gh.calls == []
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    assert press.outcome == outcome


@pytest.mark.parametrize("action", ["agent_review", "chatgpt_review"])
def test_a_review_press_is_no_work_action_any_more(tmp_path, monkeypatch, action):
    """#5826: a review press was offered only from the retired Work status, so one from an old
    page dispatches nothing and reserves nothing."""
    app, gh, _ = _route_app(tmp_path, monkeypatch, _ready)

    response = _post(_client(app), action)

    assert response.status_code == 422
    assert gh.calls == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/api/works/merge"),
        ("post", "/api/works/eerovil/agentdeck/5/start"),
        ("post", "/api/works/eerovil/agentdeck/5/epic-base"),
        ("post", "/api/works/eerovil/agentdeck/5/keeper/steps"),
        ("get", "/api/works/eerovil/agentdeck/5/keeper/steps"),
        ("put", "/api/works/eerovil/agentdeck/5/keeper/advice"),
        ("post", "/api/works/eerovil/agentdeck/5/approve-spec/claim"),
        ("post", f"{work_href(WORK.work_id)}/keeper"),
        ("post", f"{work_href(WORK.work_id)}/take-over"),
        ("post", "/api/sessions/claude_code:test:k/review-accepted"),
        ("post", "/api/sessions/claude_code:test:k/final-review"),
        ("get", "/api/sessions/claude_code:test:k/final-review"),
        ("post", "/api/sessions/claude_code:test:k/ship-now"),
        ("get", "/api/sessions/claude_code:test:k/design-review"),
        # review-request and pre-review-done now go to the Work Controller (#5822), and so
        # does a design-review POST (#5943).
    ],
)
def test_a_removed_work_route_is_gone_and_writes_nothing(tmp_path, monkeypatch, method, path):
    """#5826: the routes of the retired Work release, keeper and spec gate are removed, so a
    stale caller is answered as for any unknown route and leaves no action or outbox row."""
    app, gh, _ = _route_app(tmp_path, monkeypatch, _ready)
    client = _client(app)

    kwargs = {} if method == "get" else {"json": {}}
    response = getattr(client, method)(path, **kwargs)

    assert response.status_code in (404, 405), response.text
    assert gh.calls == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()
    outbox = app.state.control_db._conn.execute("SELECT COUNT(*) FROM scheduled_messages")
    assert outbox.fetchone()[0] == 0


def test_a_write_the_work_does_not_offer_writes_nothing(tmp_path, monkeypatch):
    app, gh, _ = _route_app(tmp_path, monkeypatch, _ready)

    response = _post(_client(app), "close")

    assert response.status_code == 409 and "not offered" in response.text
    assert gh.calls == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()


def test_a_close_runs_as_the_owners_non_human_authority(tmp_path, monkeypatch):
    app, gh, _ = _closable_app(tmp_path, monkeypatch)
    monkeypatch.setenv("GH_TOKEN", "service-token")

    response = _post(_client(app), "close")

    assert response.status_code == 200
    assert 'data-wd-receipt="sent"' in response.text and f"Closed {ISSUE}" in response.text
    ((_argv, stdin, repo),) = gh.calls
    assert stdin is None and repo == f"{ORG}/agentdeck"
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    assert (press.action, press.state, press.action_id) == ("close", "sent", "press-0001")


def test_a_refused_authority_is_a_failed_press_that_may_be_retried(tmp_path, monkeypatch):
    app, gh, _ = _closable_app(
        tmp_path, monkeypatch,
        gh=_Gh(gh_cli.GitHubRefusal("github: no GitHub authority configured for owner x")),
    )

    response = _post(_client(app), "close")

    assert response.status_code == 409 and "no GitHub authority" in response.text
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    assert press.state == "failed"


def test_close_closes_the_source_issue_as_completed(tmp_path, monkeypatch):
    app, gh, _ = _closable_app(tmp_path, monkeypatch)

    response = _post(_client(app), "close")

    assert response.status_code == 200 and f"Closed {ISSUE}" in response.text
    assert gh.calls[0][0] == ["/usr/bin/gh", "issue", "close", "5", "--repo", f"{ORG}/agentdeck",
                              "--reason", "completed"]


def _merged_open():
    """Every pull request merged, the issue still open, the chat asks a question (#4631)."""
    return replace(
        _unstarted(), start_label="", unsettled_registered=False,
        attention=(_ask(),),
        outputs=tuple(replace(o, state="merged") for o in _ready().outputs),
    )


def _no_pulls_open():
    """No pull request at all, the issue still open (#4631)."""
    return replace(_merged_open(), outputs=(), work_state="open", issue_title="Why?")


@pytest.mark.parametrize("made", [_merged_open, _no_pulls_open])
def test_closing_a_work_with_nothing_open_finishes_it_and_redraws_the_front_page(
    tmp_path, monkeypatch, made
):
    app, gh, holder = _route_app(tmp_path, monkeypatch, made)
    refreshed = []

    async def reread(keys, *, limit):
        refreshed.append((list(keys), limit))
        return 1

    app.state.issues = SimpleNamespace(refresh_issue_records=reread)

    class Overview:
        async def refresh(self):
            refreshed.append(app.state.control_db.work_signoffs()[WORK.work_id][1])

    app.state.work_overview = Overview()
    app.state.control_db.put_off_work(WORK.work_id, "2099-01-04T07:00:00+00:00", [], "")

    assert _post(_client(app), "close").status_code == 200 and len(gh.calls) == 1
    read, finished = refreshed  # the closed issue is read, then the front page is rebuilt
    assert read == ([(WORK.repository, WORK.number)], 1) and finished is not None
    assert app.state.control_db.work_dates() == {}
    assert app.state.control_db.work_live_check(WORK.work_id) is None


def test_an_uncertain_close_records_no_finish(tmp_path, monkeypatch):
    app, _gh, _ = _route_app(
        tmp_path, monkeypatch, _merged_open, gh=_Gh((1, b"", b"HTTP 404"))
    )

    assert _post(_client(app), "close").status_code == 202
    assert app.state.control_db.work_signoffs() == {}


def test_a_merged_works_close_is_worked_out_again_at_the_press(tmp_path, monkeypatch):
    app, gh, holder = _route_app(tmp_path, monkeypatch, _merged_open)
    for now in (
        replace(holder["card"], attention=(_ask("mcp_form"),)),
        replace(holder["card"], outputs=_ready().outputs),
    ):
        holder["card"] = now
        assert _post(_client(app), "close").status_code == 409
    assert gh.calls == []


def test_close_is_confirmed_unless_the_works_merges_are_done():
    def confirm(work):
        shown = buttons(work, operator_attention(work, work_status(work)))
        (close,) = [item for item in shown if item.action == "close"]
        # Asked first exactly where it is not the suggested step, so quiet (#6067).
        assert close.quiet is bool(close.confirm)
        assert not any(item.quiet for item in shown if item.action != "close")
        return close.confirm

    asks = "Close this Work's issue on GitHub?"
    assert confirm(_unstarted()) == confirm(_no_pulls_open()) == asks
    assert confirm(_merged_open()) == ""
    # Merged, but the agent still owes the live check (#6119); a failed close is the person's.
    for cause, party, expected in (
        ("live check pending", "agent", asks),
        ("live check failed", "agent", asks),
        ("close unknown", "owner", ""),
        ("close refused", "owner", ""),
    ):
        view = ControllerView(True, "blocked", (Blocker(cause, WORK.work_id, party, "next"),))
        assert confirm(replace(_merged_open(), controller=view)) == expected, cause
    assert confirm(replace(_merged_open(), controller=ControllerView(True, "working"))) == ""
    for why, expected in ((COLD, asks), (NOT_RUN, "")):
        assert confirm(replace(_merged_open(), controller=unknown(why))) == expected, why
    closed = tuple(replace(output, state="closed") for output in _merged_open().outputs)
    assert confirm(replace(_no_pulls_open(), outputs=closed)) == asks


@pytest.mark.parametrize("action", ["start", "close"])
def test_an_action_the_work_no_longer_offers_is_refused_before_any_write(
    tmp_path, monkeypatch, action
):
    app, gh, holder = _closable_app(tmp_path, monkeypatch)
    # The row offered the action; by the time the press lands the Work moved on.
    holder["card"] = _idle()

    response = _post(_client(app), action)

    assert response.status_code == 409 and "not offered" in response.text
    assert 'data-wd-receipt="refused"' in response.text
    assert gh.calls == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()


@pytest.mark.parametrize(
    "headers",
    [{"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}],
    ids=["origin", "fetch-site"],
)
def test_a_cross_site_press_is_refused(tmp_path, monkeypatch, headers):
    app, gh, _ = _closable_app(tmp_path, monkeypatch)

    response = _post(_client(app), "close", **headers)

    assert response.status_code == 403 and gh.calls == []


@pytest.mark.parametrize("action", ["start", "close"])
def test_a_replayed_press_answers_with_what_it_did_and_writes_once(tmp_path, monkeypatch, action):
    app, gh, holder = _closable_app(tmp_path, monkeypatch)
    holder["card"] = replace(holder["card"], start_label="claude")
    client = _client(app)

    first = _post(client, action)
    again = _post(client, action)

    assert first.status_code == again.status_code == 200
    assert "Already sent" in again.text and len(gh.calls) == 1
    if action == "start":
        assert "Start requested" in first.text
        assert gh.calls[0][0] == [
            "/usr/bin/gh",
            "issue",
            "edit",
            str(WORK.number),
            "--repo",
            WORK.repository,
            "--add-label",
            "claude",
        ]


@pytest.mark.parametrize(
    "data",
    [{"action": "close"}, {"action": "close", "client_action_id": "short"},
     {"action": "close", "client_action_id": "bad id with spaces"}],
    ids=["missing", "too-short", "malformed"],
)
def test_a_press_without_a_usable_action_id_writes_nothing(tmp_path, monkeypatch, data):
    app, gh, _ = _closable_app(tmp_path, monkeypatch)
    client = _client(app)

    first = client.post(URL, data=data)
    replay = client.post(URL, data=data)

    for response in (first, replay):
        assert response.status_code == 422 and "no usable action ID" in response.text
    # Neither the press nor its replay was given an id of its own, so neither wrote.
    assert gh.calls == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()


def test_a_second_press_inside_the_window_is_refused(tmp_path, monkeypatch):
    app, gh, _ = _closable_app(tmp_path, monkeypatch)
    client = _client(app)

    _post(client, "close", "press-0001")
    second = _post(client, "close", "press-0002")

    assert second.status_code == 409 and "was sent" in second.text and len(gh.calls) == 1


@pytest.mark.parametrize(
    "answer",
    [TimeoutError("timed out"), (1, b"", b"HTTP 502")],
    ids=["no-answer", "no-success"],
)
@pytest.mark.parametrize("action", ["start", "close"])
def test_an_uncertain_write_is_never_made_again(tmp_path, monkeypatch, action, answer):
    app, gh, _ = _closable_app(tmp_path, monkeypatch, gh=_Gh(answer))
    client = _client(app)

    first = _post(client, action, "press-0001")
    replay = _post(client, action, "press-0001")
    fresh = _post(client, action, "press-0002")

    assert first.status_code == 202 and 'data-wd-receipt="uncertain"' in first.text
    assert "will not be sent again" in first.text
    assert replay.status_code == 202 and "may already have been sent" in replay.text
    assert fresh.status_code == 409 and "may have been sent" in fresh.text
    assert len(gh.calls) == 1
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    assert press.outcome is None and press.state == "uncertain"


def test_a_press_known_not_to_have_been_sent_may_be_pressed_again(tmp_path, monkeypatch):
    app, gh, _ = _closable_app(tmp_path, monkeypatch)
    from agentdeck.web import routes_works

    monkeypatch.setattr(routes_works.shutil, "which", lambda name: None)
    client = _client(app)

    missing = _post(client, "close", "press-0001")
    monkeypatch.setattr(routes_works.shutil, "which", lambda name: "/usr/bin/gh")
    retried = _post(client, "close", "press-0002")

    assert missing.status_code == 409 and "gh is not available" in missing.text
    assert retried.status_code == 200 and len(gh.calls) == 1


def test_the_work_page_shows_the_controls_and_the_last_press(tmp_path, monkeypatch):
    app, _gh, _ = _closable_app(tmp_path, monkeypatch)
    from agentdeck.web.work_view import WorkDetail, render_work_sections

    client = _client(app)
    _post(client, "close")
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    detail = WorkDetail(card=_unstarted(), workspace=None, chats=(),
                        last_action=press)

    status = dict(render_work_sections(app.state.templates, detail))["status"]

    assert f'hx-post="{URL}"' in status and 'value="close"' in status
    assert 'hx-confirm="Close this Work' in status
    assert 'data-work-last-action="close"' in status and f"Closed {ISSUE}" in status
    # Once the timeline has something newer, the old receipt goes (#6070); a failed one stays.
    from agentdeck.work_timeline import Event, Row, Timeline

    for newer, outcome, shown in ((-1, "done", True), (1, "done", False), (1, "failed", True),
                                  (1, None, True)):
        event = Event(press.reserved + timedelta(minutes=newer), "x", "Later", "agent")
        later = replace(detail, timeline=Timeline(rows=(Row(event=event),)),
                        last_action=replace(press, outcome=outcome))
        drawn = dict(render_work_sections(app.state.templates, later))["status"]
        assert ("data-work-last-action" in drawn) == shown
    # Nothing on the page copies or opens GitHub.
    assert "data-github-handoff" not in status and "new_comment_field" not in status


# --- in the browser ------------------------------------------------------------------------------


def _held_app(tmp_path, monkeypatch):
    """A real Release blocked Work: the Work Controller holds it for the owner."""
    from test_work_ui import WORK as UI_WORK
    from test_work_ui import _add, _app, _hold

    from agentdeck.web import routes_works

    app = _app(tmp_path)
    worker = _add(app, "claude_code:test:worker", UI_WORK, title="Worker chat")
    _hold(app, UI_WORK)
    monkeypatch.setattr(routes_works.shutil, "which", lambda name: "/usr/bin/gh")
    gh = _Gh()
    monkeypatch.setattr(gh_cli, "run_once", gh)
    return app, gh, worker


def _chats_come_without_their_work(monkeypatch):
    """A phone's chat shows its own Work buttons only when no Work sits above it (#6187)."""
    from agentdeck.web import routes_works

    monkeypatch.setattr(routes_works, "chat_page_work_path", lambda app, work_id: "")


async def _no_overflow(page, width: int, scope: str = "main") -> None:
    overflow = await page.evaluate(
        # A wide front page's board scrolls sideways (#5131): a column's content is held to its
        # column, and a column to the screen only through the board, which must fit.
        """([w, scope]) => [...document.querySelectorAll(scope + ' *')].filter(node => {
            if (!node.getClientRects().length) return false;
            // A chat's page keeps its closed diff off the screen, for its slide.
            if (node.closest('.session-diff')) return false;
            const lane = node.closest('.front-lane');
            if (lane === node) return false;
            const edge = lane ? lane.getBoundingClientRect().right : w;
            return node.getBoundingClientRect().right > edge + 1;
        }).map(node => node.className || node.tagName)""",
        [width, scope],
    )
    assert overflow == []


@pytest.mark.browser
@pytest.mark.asyncio
async def test_an_open_chats_merge_goes_while_its_agent_works(tmp_path, monkeypatch):
    """#6126: Merge leaves an open chat page once the agent runs a turn, with no reload, and
    comes back for the newest Ready. A press's answer outlives the update."""
    from conftest import async_playwright
    from test_web import _live_server
    from test_work_ui import WORK as UI_WORK
    from test_work_ui import _add, _app

    from agentdeck.work_controller import view as cv

    _chats_come_without_their_work(monkeypatch)
    app = _app(tmp_path)
    press = Blocker("needs Merge press", UI_WORK.work_id, "owner", "press Merge on the Work page")
    ready = [3]

    async def read(_app, _ids):
        return None

    monkeypatch.setattr(cv, "read_views", read)
    monkeypatch.setattr(cv, "view_of", lambda _app, work_id: ControllerView(
        known=True, status="waiting for Merge", blockers=(press,), ready_seq=ready[0]
    ) if work_id == UI_WORK.work_id else None)
    worker = "claude_code:test:worker"

    async def turn(thinking):
        _add(app, worker, UI_WORK, title="Worker chat", thinking=thinking)
        await app.state.work_overview.refresh()

    await turn(False)
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 760},
                                      service_workers="block")

        async def shot(name):
            if shots:
                await page.screenshot(path=str(Path(shots) / f"issue-6126-{name}.png"))

        await page.goto(base + f"/sessions/{worker}")
        slot = page.locator("[data-session-work-actions]")
        merge = slot.locator('button[data-front-action="merge"]')
        await merge.wait_for()
        await shot("1-ready")
        await turn(True)
        await merge.wait_for(state="detached")
        assert not await slot.is_visible()  # empty, it takes no room
        await shot("2-agent-works")
        ready[0] = 4
        await turn(False)
        await slot.locator('input[name="confirmed"][value="4"]').wait_for(state="attached")
        await shot("3-stopped")
        # No services process here, so the press is refused; its answer stays all the same.
        page.once("dialog", lambda dialog: dialog.accept())
        await merge.click()
        answer = slot.locator(".work-action-result > *").first
        await answer.wait_for()
        await turn(True)
        await merge.wait_for(state="detached")
        assert await answer.is_visible()
        await browser.close()


@pytest.mark.browser
@pytest.mark.asyncio
async def test_a_work_chat_presses_its_works_button_on_a_phone_not_beside_the_work(
    tmp_path, monkeypatch
):
    """#2972: on a phone the chat's Work buttons sit under its chips, and a press answers in
    their own slot. On a desktop, where the Work column beside the chat offers the same
    buttons, the chat shows none."""
    from conftest import async_playwright
    from test_web import _live_server

    _chats_come_without_their_work(monkeypatch)
    app, work, worker, _manual, _card = _closed_chat_app(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 760},
                                      service_workers="block")
        await page.goto(base + f"/sessions/{worker}")
        row = page.locator("[data-session-work-actions]")
        finish = row.locator('button[data-front-action="finish"]')
        await finish.wait_for()
        await _no_overflow(page, 390, "#session-action-bar")
        if screenshot_dir:
            await page.locator("#session-action-bar").screenshot(
                path=str(Path(screenshot_dir) / "issue-2972-chat-work-actions-390.png")
            )
        await finish.click()
        await row.locator(".work-action-result").get_by_text("Finished").wait_for()

        desk = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await desk.goto(base + f"/sessions/{worker}")
        await desk.locator(".front-columns > .work-column .work-main").wait_for()
        assert not await desk.locator("[data-session-work-actions]").is_visible()
        await browser.close()

    assert app.state.control_db.work_signoffs()[work.work_id][1] is not None


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("width", [1024, 320])
async def test_a_needs_you_row_carries_no_action_and_swaps_in_place(
    tmp_path, monkeypatch, width
):
    """#2254: a front-page row names the wait and opens the Work; every action is there."""
    from conftest import async_playwright
    from test_web import _live_server
    from test_work_ui import WORK as UI_WORK
    from test_work_ui import _add

    app, gh, _worker = _held_app(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": width, "height": 700},
                                      service_workers="block")
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/")
        row = page.locator(f'#works-chats [data-work-id="{UI_WORK.work_id}"]')
        await row.wait_for()
        await page.wait_for_function("() => window.__sseOpen === true")
        assert await row.locator("[data-front-action], form").count() == 0
        assert await row.get_attribute("data-op-category") == "release_blocked"
        assert await row.locator(".fr-body").get_attribute("href") == work_href(UI_WORK.work_id)
        await _no_overflow(page, width)
        assert await page.evaluate("() => document.documentElement.scrollWidth") <= width
        before = await row.get_attribute("data-work-rev")

        # A live update replaces the row whole. The chat is renamed, a real change to the
        # card: the first pass already shows the chat, so adding it again changes nothing.
        await row.evaluate("el => { el.__before = true; }")
        _add(app, "claude_code:test:worker", UI_WORK, title="Worker chat, renamed")
        await app.state.work_overview.refresh()
        await page.wait_for_function(
            "([id, rev]) => { const el = document.querySelector("
            "`#works-chats [data-work-id=\"${id}\"]`);"
            " return el && !el.__before && el.dataset.workRev !== rev; }",
            arg=[UI_WORK.work_id, before],
        )
        assert gh.calls == []
        await browser.close()


def _closed_chat_app(tmp_path, monkeypatch):
    """A Work that waits for its Finish (its issue closed), with one chat it owns and one no
    Work owns (#2972)."""
    from test_work_ui import WORK as UI_WORK
    from test_work_ui import _add, _closed

    app, gh, worker = _held_app(tmp_path, monkeypatch)
    app.state.config.work_controller = WorkControllerConfig()  # the Finish is an older Work's
    manual = _add(app, "claude_code:test:manual")
    _closed(app, {UI_WORK.number: datetime.now(UTC)})
    return app, UI_WORK, worker, manual, gh


@pytest.mark.asyncio
async def test_a_work_chat_shows_its_works_buttons_under_the_chips(tmp_path, monkeypatch):
    """#2972: a chat its Work owns offers that Work's buttons under the Issue/PR chips, posting
    to the Work's own route, with its own answer slot; a chat no Work owns offers none."""
    app, work, worker, manual, _card = _closed_chat_app(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    client = _client(app)

    page = client.get(f"/sessions/{worker}").text
    row = page.split('id="session-action-bar"', 1)[1].split("data-session-work-actions", 1)[1]
    assert f'hx-post="{work_href(work.work_id)}/visibility"' in row
    assert 'data-front-action="finish"' in row and 'data-front-action="pause"' not in row
    assert 'class="work-action-result"' in row
    # The header already links up to the Work, so Inspect is not repeated here.
    assert 'data-front-action="inspect"' not in row
    assert "data-session-work-actions" not in client.get(f"/sessions/{manual}").text
    # The press answers like it does on the Work page.
    assert "data-work-action" in row and 'hx-target="next .work-action-result"' in row


def test_a_work_chat_adds_nothing_before_the_works_are_read(tmp_path, monkeypatch):
    """Read from the front page's snapshot alone: before the first one, the chat is as it was."""
    app, _work, worker, _manual, _card = _closed_chat_app(tmp_path, monkeypatch)
    page = _client(app).get(f"/sessions/{worker}").text
    # Only the empty slot the live updates fill (#6126).
    row = page.split("data-session-work-actions", 1)[1].split('id="worker-exit-slot"', 1)[0]
    assert "data-front-action" not in row


def test_chat_work_actions_drops_links_to_the_same_chat(tmp_path):
    from types import SimpleNamespace

    from agentdeck.web import work_view
    from agentdeck.work_actions import ActionButton

    card = SimpleNamespace(work_id="w", href="/works/w", chat_key="k", chat_href="/chats/c1")
    overview = SimpleNamespace(cards=(card,))
    app = SimpleNamespace(state=SimpleNamespace(work_overview=SimpleNamespace(overview=overview)))
    offered = (
        ActionButton("open", "Open", "/chats/c1?work=w"),
        ActionButton("open", "Open", "/chats/other"),
        ActionButton("close", "Close issue"),
    )
    stub = SimpleNamespace(where_href="")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(work_view, "work_status", lambda _card: stub)
        patch.setattr(work_view, "operator_attention", lambda *_a: object())
        patch.setattr(work_view, "buttons", lambda *_a, **_k: offered)
        named, shown = work_view.chat_work_actions(app, "w", ("/chats/c1", "/sessions/k"))
        assert work_view.chat_work_actions(app, "missing", ()) == (None, ())
        assert work_view.chat_work_actions(app, None, ()) == (None, ())

    assert named is card
    assert [(b.action, b.href) for b in shown] == [("open", "/chats/other"), ("close", "")]


# --- a press acted on reads in the past tense (#2460) -------------------------------------------


def test_a_merge_press_reads_as_done_once_the_work_merged():
    """issues#485: a press's receipt reads in the past tense once it was acted on."""
    from agentdeck.web.work_view import WorkDetail

    merge = _press("merge", ago_s=3000)
    open_ = WorkDetail(_idle(), None, (), (), last_action=merge)
    merged = WorkDetail(_idle(rows={PR.lower(): _row("merged")}), None, (), (), last_action=merge)

    assert open_.last_action_followed == ""
    assert merged.last_action_followed == "Merge asked; merged"


def test_the_decks_own_writes_never_stand_for_a_press_on_the_work(tmp_path):
    """A7 of #6840, #5995: old issue posts and the deck's own writes are no press."""
    db = Db(tmp_path / "control.sqlite3")
    db.reserve_work_action("press-merge-01", WORK.work_id, "merge")
    for action in (
        "post_to_issue",
        "question-mirror",
        "board-answer",
        "helper-receipt",
        "reviewer_comment",
    ):
        db.reserve_work_action(f"deck-{action}", WORK.work_id, action)
    assert [p.action for p in db.load_work_actions(WORK.work_id, limit=1)] == ["merge"]
