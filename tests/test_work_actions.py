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
from uuid import uuid4

import pytest
from public_copy import private_feature
from test_work_attention import HEAD, ORG, PR, STOPPED_CHAT, WORK, _derived, _row
from test_work_attention import _work as _work_of

from agentdeck import chat_review, gh_cli, spoken_merge
from agentdeck import chat_review as _chat_review
from agentdeck.voice_mode import VOICE_LINE
from agentdeck.work_actions import (
    CONFIRMS,
    RECENT_ACTION_S,
    TRIED_COMMENT,
    WRITES,
    Refused,
    WorkActionPress,
    approval_refusal,
    buttons,
    merge_approval_control,
    plan,
    recent_press,
    tried_buttons,
)
from agentdeck.work_attention import operator_attention
from agentdeck.work_facts import OutputFact
from agentdeck.work_overview import work_href
from agentdeck.work_story import work_status

ISSUE = f"{ORG}/agentdeck#5"


def _idle(**extra):
    """A Work with its pull request open that waits on nobody."""
    return _work_of(**extra)


def _stopped(**extra):
    """A Needs retry Work: a chat on it stopped, and nothing restarts it by itself."""
    return _work_of(attention=(STOPPED_CHAT,), **extra)


def _reviewing(**extra):
    """A Work the deck runs whose ready pull request no reviewer took (#2960)."""
    return _work_of(derived=_derived("review_stuck", "No reviewer runs"), **extra)


def _ready(**extra):
    """A Work the deck runs, reviewed and tested and waiting on a person's Merge (#2960)."""
    return _work_of(derived=_derived("ready", "Reviewed and tested"), **extra)


def _unstarted(**extra):
    """An open issue no agent works on (#3558): Start agent, or Close issue (#3562)."""
    return replace(_work_of(**extra), start_label="agent")


def _tried(**extra):
    """A merged Work whose agent recorded that only a person can try it live (#4210)."""
    return _work_of(derived=_derived("try_wait", "Waiting for a try"), **extra)


def _planned(work, action: str):
    return plan(action, work, operator_attention(work, work_status(work)))


# --- what each action does ----------------------------------------------------------------------

@pytest.mark.parametrize(
    ("work", "action", "kind", "body"),
    [
        (_unstarted, "close", "close", "completed"),
        (_unstarted, "start", "add_label", "agent"),
        pytest.param(
            _reviewing, "chatgpt_review", "chatgpt_review", "",
            marks=private_feature(_chat_review),
        ),
        pytest.param(
            _reviewing, "agent_review", "agent_review", "",
            marks=private_feature(_chat_review),
        ),
    ],
    ids=["close", "start", "chatgpt-review", "agent-review"],
)
def test_each_deck_write_makes_one_fixed_write_on_the_source_issue(work, action, kind, body):
    step = _planned(work(), action)

    assert (step.kind, step.issue, step.body) == (kind, ISSUE, body)


def test_works_close_is_offered_only_while_the_work_waits_for_a_try():
    """#4210: one press, no confirm; Doesn't work is only a link to the message box."""
    work = _tried()

    ok, bad = tried_buttons(work)
    step = plan("tried_ok", work, None)

    assert (ok.action, ok.confirm, ok.route) == ("tried_ok", "", "action")
    assert (bad.action, bad.href) == ("tried_bad", f"{work.href}#work-message")
    assert tried_buttons(work, page=True)[1].href == "#work-message"
    assert tried_buttons(_idle()) == ()
    assert (step.kind, step.issue, step.body) == ("close", ISSUE, "completed")
    assert step.comment.startswith("Tried live by a person")
    for other in (_idle(), _ready()):
        with pytest.raises(Refused, match="not offered"):
            plan("tried_ok", other, operator_attention(other, work_status(other)))


def test_merge_is_a_confirmed_form():
    """#2324: Merge no longer hands `/merge` to GitHub; it is one press, and it asks first."""
    work = _ready()
    attention = operator_attention(work, work_status(work))

    (control,) = [button for button in buttons(work, attention) if button.action == "merge"]

    assert (control.href, control.route) == ("", "action")
    assert control.confirm.startswith("Merge this Work?")


def test_merge_is_refused_for_a_work_the_deck_does_not_release():
    work = _ready()

    with pytest.raises(Refused, match="does not release"):
        plan("merge", work, operator_attention(work, work_status(work)))
    # An epic the deck releases merges by its Release alone (#5269).
    with pytest.raises(Refused, match="merges by Release"):
        plan("merge", replace(work, epic_release=True), None, deck_release=True)


def test_the_writes():
    assert WRITES == {
        "close",
        "agent_review",
        "chatgpt_review",
        "merge",
        "approve_merge",
        "withdraw_merge",
        "start",
        "ship_now",
        "tried_ok",
        "release",
        "approve_spec",
        "final_approve",
        "final_ship",
        "final_decline",
    }


def test_release_is_offered_only_on_an_epic_branch_epic_the_deck_releases():
    """#5261: one Release on an ``epic-branch`` epic; the press checks the rest on GitHub."""
    from agentdeck.work_actions import RELEASE, release_control

    epic = SimpleNamespace(
        work_id="github_issue:eerovil/agentdeck#7", labels=("epic-branch",), finished_at=None
    )
    button = release_control(epic, True)
    assert button is not None and button.action == RELEASE and "one after another" in button.confirm
    assert release_control(epic, False) is None
    assert release_control(SimpleNamespace(**{**epic.__dict__, "labels": ()}), True) is None
    step = plan(RELEASE, epic, None, deck_release=True)
    assert (step.kind, step.repository, step.number) == ("epic_release", "eerovil/agentdeck", 7)
    # Its release merged (#5317): what it opens later has the ordinary Merge.
    over = SimpleNamespace(**epic.__dict__, epic_merges="it merges by Merge.")
    assert release_control(over, True) is None
    with pytest.raises(Refused, match="merges by Merge"):
        plan(RELEASE, over, None, deck_release=True)
    with pytest.raises(Refused, match="not labelled"):
        plan(RELEASE, SimpleNamespace(**{**epic.__dict__, "labels": ()}), None, deck_release=True)


def test_an_epics_one_button_is_release():
    """#5269: a ready epic offers Release where any other Work offers Merge, never both."""
    work = replace(_ready(), epic_release=True)
    shown = operator_attention(work, work_status(work)).actions
    plain = operator_attention(_ready(), work_status(_ready())).actions
    assert shown == tuple("release" if action == "merge" else action for action in plain)
    assert "merge" in plain and "release" in shown
    assert "Release is offered" in approval_refusal("approve_merge", work, None, "offered")
    assert "a later fix needs a new press" in CONFIRMS["release"]


def test_merge_when_ready_and_withdraw_follow_the_releases_press():
    """#3320: offered from the release's own state on a Work not yet ready."""
    work = _idle()
    attention = operator_attention(work, work_status(work))
    assert plan("approve_merge", work, attention, approval="offered").kind == "deck_merge"
    assert plan("withdraw_merge", work, attention, approval="approved").kind == "deck_withdraw"
    for action, approval, why in [
        ("approve_merge", "", "does not hold this Work's merges"),  # auto_release, or not ours
        ("approve_merge", "approved", "already approved"),
        ("withdraw_merge", "offered", "no Merge approval stands"),
    ]:
        with pytest.raises(Refused, match=why):
            plan(action, work, attention, approval=approval)
    closed = _idle(rows={PR.lower(): _row("merged")})
    with pytest.raises(Refused, match="no open pull request"):
        plan("approve_merge", closed, None, approval="offered")
    ready = _ready()
    with pytest.raises(Refused, match="Merge is offered instead"):
        plan("approve_merge", ready, operator_attention(ready, work_status(ready)),
             approval="offered")
    # #4294: a question over a ready pull request keeps its Merge, so the press is planned.
    asked = _work_of(derived=_derived("asked_in_chat", "Needs you", ready_pr=7))
    attention = operator_attention(asked, work_status(asked))
    assert plan("merge", asked, attention, deck_release=True).kind == "deck_merge"
    with pytest.raises(Refused, match="Merge is offered instead"):
        plan("approve_merge", asked, attention, approval="offered")
    # #5225: In testing offers Merge itself, on its row and the Work page, so not Merge when
    # ready; the press goes to the release like Ready for merge's.
    tested = _work_of(derived=_derived("testing", "x", tester="Kuutti", pr=7))
    assert [b.action for b in tried_buttons(tested)] == ["merge"]
    assert plan("merge", tested, None, deck_release=True).kind == "deck_merge"
    with pytest.raises(Refused, match="Merge is offered instead"):
        plan("approve_merge", tested, None, approval="offered")
    # #5109: under a headline that hides In testing (a question, or a turn on the tester's
    # fault) Merge when ready waits: it would merge their fix before they see it. A press made
    # before the hand-over can still be withdrawn.
    for kind in ("question", "working", "review"):
        tested = _work_of(derived=_derived(kind, "x", tester="Kuutti"))
        with pytest.raises(Refused, match="a person is testing it"):
            plan("approve_merge", tested, operator_attention(tested, work_status(tested)),
                 approval="offered")
        assert merge_approval_control(tested, None, "offered") is None, kind
        assert merge_approval_control(tested, None, "approved").label == "Withdraw", kind


@pytest.mark.parametrize(
    ("work", "action", "status"),
    [
        (_ready, "close", 409),
        (_reviewing, "hide", 422),  # a link or unknown id is not a write
        (_reviewing, "rm -rf", 422),
        (_reviewing, "pause", 422),  # removed (#5707), as a page open since before may ask
        (_reviewing, "resume", 422),
    ],
    ids=["close-not-offered", "hide", "garbage", "pause", "resume"],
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


@private_feature(_chat_review)
def test_chatgpt_review_covers_the_whole_work_wherever_its_pull_requests_are():
    """#2637: one chat about the issue, listing every open pull request — no longer a refusal
    for one in another repository (#2234), nor a review of that one alone (#2395)."""
    work = _reviewing()
    found_by = "chat_registration"
    elsewhere = OutputFact(
        f"https://github.com/{ORG}/store/pull/3374", f"{ORG}/store", 3374, found_by, "open"
    )
    gone = OutputFact(
        f"https://github.com/{ORG}/store/pull/3370", f"{ORG}/store", 3370, found_by, "closed"
    )
    work = replace(work, outputs=(*work.outputs, elsewhere, gone))

    step = plan("chatgpt_review", work, operator_attention(work, work_status(work)))

    assert (step.kind, step.issue) == ("chatgpt_review", ISSUE)
    assert step.pulls == (
        *(f"{o.repository}#{o.number}" for o in work.outputs[:-2]),
        f"{ORG}/store#3374",
    )


@private_feature(_chat_review)
def test_the_same_repository_in_another_case_is_not_another_repository():
    work = _reviewing()
    shouted = replace(work.outputs[0], repository=f"{ORG.upper()}/AgentDeck")
    work = replace(work, outputs=(shouted,))

    assert plan("chatgpt_review", work, operator_attention(work, work_status(work))).issue == ISSUE


@private_feature(_chat_review)
def test_the_row_and_the_page_offer_the_same_controls():
    work = _reviewing()
    attention = operator_attention(work, work_status(work))

    row = buttons(work, attention)
    page = buttons(work, attention, page=True)

    assert [b.action for b in row][1:] == ["agent_review", "chatgpt_review", "review", "hide"]
    assert [b.action for b in page][1:] == [b.action for b in row][1:]
    review = row[-2]
    assert (review.href, review.external) == (PR, True)
    # Hide changes only this deck, so it posts to the visibility route, not the action one.
    assert (row[-1].route, row[1].route) == ("visibility", "action")
    parked = _stopped()
    attention = operator_attention(parked, work_status(parked))
    assert [b.action for b in buttons(parked, attention)] == ["inspect", "hide"]
    # Inspect opens the Work page, so the Work page itself does not offer it; a hidden Work
    # does not offer Hide again.
    assert [b.action for b in buttons(parked, attention, page=True)] == ["hide"]
    assert [b.action for b in buttons(parked, attention, page=True, hidden=True)] == []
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


def _route_app(tmp_path, monkeypatch, make=_reviewing, *, gh: _Gh | None = None, **extra):
    from test_web import _app_with_state

    from agentdeck.web import routes_works
    from agentdeck.web.work_view import WorkDetail

    app = _app_with_state(tmp_path)
    work = make(**extra)
    holder = {"card": work}

    async def detail(_app, ref, **_kw):
        assert ref == WORK
        return WorkDetail(card=holder["card"], workspace=None, chats=(), verifications=())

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
    """Every pull request merged, the issue still open, the chat's last reply a question (#4631)."""
    return replace(
        _unstarted(), start_label="", unsettled_registered=False,
        derived=_derived("asked_in_chat", "asked"),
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
    app.state.control_db.hide_work(WORK.work_id, None)

    assert _post(_client(app), "close").status_code == 200 and len(gh.calls) == 1
    read, finished = refreshed  # the closed issue is read, then the front page is rebuilt
    assert read == ([(WORK.repository, WORK.number)], 1) and finished is not None
    assert app.state.control_db.hidden_works() == {}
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
        replace(holder["card"], derived=_derived("question", "asked")),
        replace(holder["card"], outputs=_ready().outputs),
    ):
        holder["card"] = now
        assert _post(_client(app), "close").status_code == 409
    assert gh.calls == []


def test_close_is_confirmed_unless_the_works_merges_are_done():
    def confirm(work):
        shown = buttons(work, operator_attention(work, work_status(work)))
        return next(item.confirm for item in shown if item.action == "close")

    asks = "Close this Work's issue on GitHub?"
    assert confirm(_unstarted()) == confirm(_no_pulls_open()) == asks
    assert confirm(_merged_open()) == ""
    closed = tuple(replace(output, state="closed") for output in _merged_open().outputs)
    assert confirm(replace(_no_pulls_open(), outputs=closed)) == asks


def test_works_close_closes_records_verified_and_finishes_once(tmp_path, monkeypatch):
    app, gh, _ = _route_app(tmp_path, monkeypatch, _tried)
    order = []

    async def reread(_keys, *, limit):
        order.append("reread")

    async def refresh():
        order.append("refresh")

    app.state.issues = SimpleNamespace(refresh_issue_records=reread)
    app.state.work_overview = SimpleNamespace(refresh=refresh)
    client = _client(app)

    first = _post(client, "tried_ok")
    again = _post(client, "tried_ok")

    assert order == ["reread", "refresh"]

    assert first.status_code == again.status_code == 200 and len(gh.calls) == 1
    assert gh.calls[0][0][-4:] == ["--reason", "completed", "--comment", TRIED_COMMENT]
    check = app.state.control_db.work_live_check(WORK.work_id)
    assert (check.result, check.note) == ("verified", "tried live by a person")
    assert app.state.control_db.work_signoffs()[WORK.work_id][1] is not None


def test_an_unconfirmed_works_close_records_no_live_check(tmp_path, monkeypatch):
    app, gh, _ = _route_app(tmp_path, monkeypatch, _tried, gh=_Gh((1, b"", b"HTTP 404")))

    response = _post(_client(app), "tried_ok")

    assert response.status_code == 202  # it may have closed: nothing is recorded or retried
    assert app.state.control_db.work_live_check(WORK.work_id) is None


def test_an_action_the_work_no_longer_offers_is_refused_before_any_write(tmp_path, monkeypatch):
    app, gh, holder = _closable_app(tmp_path, monkeypatch)
    # The row offered Close; by the time the press lands the Work moved on.
    holder["card"] = _idle()

    response = _post(_client(app), "close")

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


def test_a_replayed_press_answers_with_what_it_did_and_writes_once(tmp_path, monkeypatch):
    app, gh, _ = _closable_app(tmp_path, monkeypatch)
    monkeypatch.setattr(chat_review, "open_review", None)  # never reached
    client = _client(app)

    first = _post(client, "close")
    again = _post(client, "close")

    assert first.status_code == again.status_code == 200
    assert "Already sent" in again.text and len(gh.calls) == 1
    # The same id for another action is not a replay.
    other = _post(client, "chatgpt_review")
    assert other.status_code == 409 and "something else" in other.text and len(gh.calls) == 1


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
def test_an_uncertain_write_is_never_made_again(tmp_path, monkeypatch, answer):
    app, gh, _ = _closable_app(tmp_path, monkeypatch, gh=_Gh(answer))
    client = _client(app)

    first = _post(client, "close", "press-0001")
    replay = _post(client, "close", "press-0001")
    fresh = _post(client, "close", "press-0002")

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


@private_feature(_chat_review)
def test_chatgpt_review_is_the_existing_review_workflow(tmp_path, monkeypatch):
    app, gh, _ = _route_app(tmp_path, monkeypatch)
    asked: list[tuple[str, bool]] = []

    async def open_review(
        config,
        target,
        *,
        start=True,
        pulls=(),
        board=None,
        releases=None,
        earlier=None,
        shipped=None,
        pressed=False,
        read_epic=None,
        strictness=None,
        ledger=None,
    ):
        asked.append((target, start))
        assert pulls == (f"{ORG}/agentdeck#7",), "the open pull request rides along (#2637)"
        if len(asked) == 1:
            raise chat_review.ReviewError("this deck has no [chat_board] repository configured")
        return chat_review.ReviewOutcome(f"{ORG}/agentdeck", 5, "u", 12, True, task="p")

    monkeypatch.setattr(chat_review, "open_review", open_review)
    client = _client(app)

    refused = _post(client, "chatgpt_review", "press-0001")
    opened = _post(client, "chatgpt_review", "press-0002")

    assert refused.status_code == 409 and "no [chat_board] repository" in refused.text
    # A refusal is known not to have written, so the press is not held.
    assert opened.status_code == 200 and "chat #12 opened" in opened.text
    assert asked == [(ISSUE, True), (ISSUE, True)] and gh.calls == []


@private_feature(_chat_review)
def test_agent_review_opens_the_review_chat_and_starts_a_claude_reviewer_on_it(
    tmp_path, monkeypatch
):
    """#2736: the press is a Claude reviewer whose verdict the Poller accepts, not a
    ``/claude Review only`` follow-up that could post no verdict at all."""
    app, gh, _ = _route_app(tmp_path, monkeypatch)
    asked: list[tuple[str, bool]] = []
    started: list[tuple[int, str]] = []

    async def open_review(
        config,
        target,
        *,
        start=True,
        pulls=(),
        board=None,
        releases=None,
        earlier=None,
        shipped=None,
        pressed=False,
        read_epic=None,
        strictness=None,
        ledger=None,
    ):
        asked.append((target, start))
        assert pulls == (f"{ORG}/agentdeck#7",)
        return chat_review.ReviewOutcome(
            f"{ORG}/agentdeck", 5, "https://github.com/x/y/issues/12", 12, True,
            note="left for the deck to start",
        )

    class _Reviewer:
        async def start_on(self, row):
            started.append((row.number, row.title))
            # #2766: whichever kind took it, Claude or Codex, is named.
            return True, "Codex"

    monkeypatch.setattr(chat_review, "open_review", open_review)
    app.state.review_fallback = _Reviewer()

    response = _post(_client(app), "agent_review")

    assert response.status_code == 200, response.text
    assert "a Codex reviewer started on chat #12" in response.text
    # Opened without pressing ChatGPT, and the reviewer gets the chat's own review title.
    assert asked == [(ISSUE, False)]
    assert started == [(12, f"Review {ORG}/agentdeck#5")]
    assert gh.calls == []


@private_feature(_chat_review)
def test_agent_review_leaves_a_chat_someone_already_holds(tmp_path, monkeypatch):
    app, _gh, _ = _route_app(tmp_path, monkeypatch)

    async def open_review(
        config,
        target,
        *,
        start=True,
        pulls=(),
        board=None,
        releases=None,
        earlier=None,
        shipped=None,
        pressed=False,
        read_epic=None,
        strictness=None,
        ledger=None,
    ):
        return chat_review.ReviewOutcome(
            f"{ORG}/agentdeck", 5, "u", 12, False, note="#12 is in-progress"
        )

    class _Reviewer:
        async def start_on(self, row):
            raise AssertionError("a held chat gets no second reviewer")

    monkeypatch.setattr(chat_review, "open_review", open_review)
    app.state.review_fallback = _Reviewer()

    response = _post(_client(app), "agent_review")

    assert response.status_code == 200 and "#12 is in-progress" in response.text


def _merge_app(tmp_path, monkeypatch):
    """A Ready for merge Work."""
    return _route_app(tmp_path, monkeypatch, _ready)


def test_a_merge_the_deck_does_not_release_writes_nothing(tmp_path, monkeypatch):
    app, gh, _ = _merge_app(tmp_path, monkeypatch)

    response = _post(_client(app), "merge")

    assert response.status_code == 409 and "does not release this Work" in response.text
    assert app.state.control_db.load_work_actions(WORK.work_id) == ()
    assert gh.calls == []


def test_merge_when_ready_is_not_sent_when_refused_and_may_be_pressed_again(
    tmp_path, monkeypatch
):
    """#3320 review: a press the release did not record is "not sent", and once a press is
    gone (withdrawn here) Merge when ready may be pressed again at once."""
    from agentdeck.web import routes_works
    from agentdeck.work_release import PressRefused

    app, _gh, _holder = _route_app(tmp_path, monkeypatch, _idle)
    state = {"approval": "offered", "refuse": True}

    class Release:
        def handles(self, work_id):
            return True

        async def request_merge(self, work_id, *, fresh=False):
            assert fresh, "Merge when ready asks for a fresh press"
            if state.pop("refuse", False):
                raise PressRefused("eerovil/agentdeck#9's diff could not be read")
            state["approval"] = "approved"
            return "no review pass yet"

        async def withdraw_merge(self, work_id):
            state["approval"] = "offered"
            return "Merge approval withdrawn"

    app.state.work_release = Release()
    real = routes_works.load_work_detail

    async def detail(app_, ref, **kw):
        return replace(await real(app_, ref, **kw), approval=state["approval"])

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    client = _client(app)
    refused = _post(client, "approve_merge", "press-0001")
    assert refused.status_code == 409 and "not sent" in refused.text
    assert "could not be read" in refused.text
    assert _post(client, "approve_merge", "press-0002").status_code == 200
    assert _post(client, "approve_merge", "press-0003").status_code == 409, "already approved"
    assert _post(client, "withdraw_merge", "press-0004").status_code == 200
    assert _post(client, "approve_merge", "press-0005").status_code == 200, "again at once"


def _spoken_app(tmp_path, monkeypatch, make, *, cards=1):
    """The deck chat exists, the owner just spoke in it, and the overview lists the Work."""
    from types import SimpleNamespace

    from agentdeck import meta_chat
    from agentdeck.web import routes_works

    app, _gh, holder = _route_app(tmp_path, monkeypatch, make)
    card = holder["card"]
    other = replace(card, work_id=card.work_id.replace("agentdeck#", "games#"))

    class Overview:
        async def current(self, *, wait=0.0):
            return SimpleNamespace(cards=(card, other)[:cards])

        async def refresh(self):
            return None

    app.state.work_overview = Overview()
    state = app.state.app_state
    monkeypatch.setattr(routes_works, "get_db", lambda request: None)
    monkeypatch.setattr(meta_chat, "is_deck_chat", lambda st, db, key: key == "deck-key")
    monkeypatch.setattr(
        state, "session_key_for_token", {"deck-token": "deck-key", "w": "work-key"}.get
    )
    _hear(state, "Merge agentdeck 5")
    presses = []

    class Release:
        def handles(self, work_id):
            return True

        async def request_merge(self, work_id, *, fresh=False):
            presses.append((work_id, fresh))
            return "waits for its tests"

    app.state.work_release = Release()
    return app, presses


def _hear(state, words, send_id=None):
    """The owner's message from a page, delivered at once."""
    send_id = send_id or f"send-{uuid4().hex}"
    state.person_message_arrived("deck-key", send_id)
    state.person_message_accepted("deck-key", send_id, words)
    return send_id


def _aged(state, **ago):
    chat = state.chat_identity_key("deck-key")
    said = state.person_words[chat]
    state.person_words[chat] = said._replace(at=said.at - timedelta(**ago))


def _say(client, work="agentdeck#5", source="deck-token"):
    return client.post("/api/works/merge", json={"work": work, "from": source})


def test_a_spoken_merge_is_the_pages_press_once_per_message(tmp_path, monkeypatch):
    """#4643: the owner's words press the Work page's own button; a repeated call for the same
    message answers with what its press did."""
    from agentdeck.web import routes_works

    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    client = _client(app)
    answer = _say(client)
    assert answer.status_code == 200, answer.text
    said = answer.json()
    assert (said["state"], said["work"], said["button"]) == ("sent", ISSUE, "Merge")
    assert "waits for its tests" in said["detail"]
    assert presses == [(WORK.work_id, False)]
    assert "Already sent" in _say(client).json()["detail"]
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    assert press.action == "merge"
    with monkeypatch.context() as late:
        late.setattr(routes_works, "SPOKEN_MERGE_S", 0)
        assert "Already sent" in _say(client).json()["detail"], "a late repeat too"
    # Also when that press failed.
    db, state = app.state.control_db, app.state.app_state
    heard = state.person_words[state.chat_identity_key("deck-key")]
    with monkeypatch.context() as failed:
        row = replace(press, outcome="failed", result="why")
        failed.setattr(db, "work_action", lambda _id: row)
        assert "was not sent: why" in _say(client).json()["detail"]
        # A resend of the message takes the words back, and the repeat tells of the press.
        failed.setattr(db, "newest_spoken_press", lambda *_: row)
        _hear(state, heard.words, heard.send_id)
        told = _say(client).json()
        assert told["state"] == "earlier" and "was not sent: why" in told["detail"]
    assert "was sent" in _say(client).json()["detail"]
    # Said again right away: the page's own double-press window.
    _hear(app.state.app_state, "Mergeä agentdeck 5.")
    again = _say(client)
    assert (again.status_code, again.json()["state"]) == (409, "refused")
    assert len(presses) == 1


def test_a_spoken_merge_before_ready_presses_merge_when_ready(tmp_path, monkeypatch):
    from agentdeck.web import routes_works

    app, presses = _spoken_app(tmp_path, monkeypatch, _idle)
    refused = _say(_client(app))
    assert refused.status_code == 409 and "does not hold this Work's merges" in refused.text
    assert presses == []
    real = routes_works.load_work_detail

    approval = "offered"

    async def detail(app_, ref, **kw):
        return replace(await real(app_, ref, **kw), approval=approval)

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    answer = _say(_client(app)).json()
    assert (answer["state"], answer["button"]) == ("sent", "Merge when ready")
    approval = "approved"
    _hear(app.state.app_state, "yes, merge 5")
    standing = _say(_client(app)).json()
    assert standing["state"] == "sent" and "already pressed" in standing["detail"]
    assert presses == [(WORK.work_id, True)]


def test_a_spoken_merge_of_a_work_in_testing_presses_its_merge(tmp_path, monkeypatch):
    """#5225: In testing offers Merge on its row with no Needs you entry; a spoken merge
    presses that Merge, not a Merge when ready it refuses."""
    from agentdeck.web import routes_works

    def testing(**extra):
        return _work_of(derived=_derived("testing", "Kuutti", tester="Kuutti", pr=7), **extra)

    app, presses = _spoken_app(tmp_path, monkeypatch, testing)
    real = routes_works.load_work_detail

    async def detail(app_, ref, **kw):
        return replace(await real(app_, ref, **kw), approval="offered")

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    answer = _say(_client(app)).json()
    assert (answer["state"], answer["button"]) == ("sent", "Merge"), answer
    assert presses == [(WORK.work_id, False)]


def test_a_spoken_merge_carries_the_final_offer_it_approves(tmp_path, monkeypatch):
    """#5738: the spoken Merge names the offer as the page's own button does."""

    def fixed(**extra):
        rows = (_final_row(open=[], complete=True),)
        return _work_of(
            derived=_derived("ready", "Ready", pr=9, final_reviews=rows, final_clear=True), **extra
        )

    app, _ = _spoken_app(tmp_path, monkeypatch, fixed)
    sent = []

    async def final_action(work_id, pull, body, *, owner):
        sent.append((pull, body["generation"], body["offer"], body["action"], owner))
        return {"ok": True}

    app.state.work_release.final_action = final_action
    assert _say(_client(app)).json()["state"] == "sent"
    assert sent == [("a/b#9", "g", "o", "approve", True)]


def test_a_spoken_merge_is_refused_without_the_owners_words_or_one_work(tmp_path, monkeypatch):
    app, presses = _spoken_app(tmp_path, monkeypatch, _ready, cards=2)
    client = _client(app)
    assert _say(client, source="w").status_code == 403, "another chat"
    assert _say(client, source="nobody").status_code == 403
    state = app.state.app_state
    state.sessions["deck-key"] = SimpleNamespace(key="deck-key")
    by_key = _say(client, source="deck-key")
    del state.sessions["deck-key"]
    assert by_key.status_code == 403, "the key is no proof: every chat can read it"
    assert _say(client, work="agentdeck#99").status_code == 404
    unclear = _say(client, work="5")
    assert unclear.status_code == 409 and len(unclear.json()["works"]) == 2
    _aged(state, hours=1)
    assert _say(client).status_code == 403, "a wake-on's turn, long after the owner spoke"
    state.withdraw_person_words("deck-key")
    assert _say(client).status_code == 403
    assert presses == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()


def test_a_spoken_merge_needs_the_owners_own_words_for_that_work(tmp_path, monkeypatch):
    """Review of #4644: a recent message of the owner's is not consent to any merge."""
    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    state, client = app.state.app_state, _client(app)
    for words in ("What is agentdeck 5 about?", "Merge agentdeck 6", "", "file an issue"):
        _hear(state, words)
        answer = _say(client)
        assert answer.status_code == 403 and "say: merge agentdeck 5" in answer.text, words
        assert "Yhdistänkö työn 5?" in answer.text, words
    _hear(state, "merge agentdeck 5")
    state.person_words.clear()
    assert _say(client).status_code == 403, "a restart forgot the words"
    # A newer message takes the request back.
    _hear(state, "merge agentdeck 5")
    _hear(state, "no, wait")
    assert _say(client).status_code == 403
    assert presses == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()


def _during_read(monkeypatch, happens):
    """``happens`` once, while the spoken call reads the Work."""
    from agentdeck.web import routes_works

    real, todo = routes_works.load_work_detail, [happens]

    async def detail(app_, ref, **kw):
        read = await real(app_, ref, **kw)
        if todo:
            todo.pop()()
        return read

    monkeypatch.setattr(routes_works, "load_work_detail", detail)


@pytest.mark.parametrize(
    "happens", ["message", "delivering", "edited", "resent", "stop", "old", "overview"]
)
def test_a_request_taken_back_while_the_work_is_read_presses_nothing(
    tmp_path, monkeypatch, happens
):
    """Review round 2 of #4644: the check is made with the reservation, not before the reads."""
    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    state = app.state.app_state
    _hear(state, "what is new", "send-old")
    asked = _hear(state, "merge agentdeck 5")
    act = {
        # An older message's id with other text, its words not read yet; a plain resend.
        "edited": lambda: state.person_message_arrived("deck-key", "send-old"),
        "resent": lambda: _hear(state, "merge agentdeck 5", asked),
        "message": lambda: _hear(state, "no, wait"),
        "delivering": lambda: state.person_message_arrived("deck-key", "send-later"),
        "stop": lambda: state.withdraw_person_words("deck-key"),
        "old": lambda: _aged(state, minutes=16),
        "overview": lambda: _hear(state, "no, wait"),
    }[happens]
    if happens == "overview":
        service = app.state.work_overview
        current = service.current

        async def slow(*, wait=0.0):
            act()
            return await current(wait=wait)

        service.current = slow
    else:
        _during_read(monkeypatch, act)
    answer = _say(_client(app))
    assert answer.status_code == 403 and "nothing was sent" in answer.text
    assert ("took the request back" in answer.text) is (happens != "overview")
    assert presses == [] and app.state.control_db.load_work_actions(WORK.work_id) == ()


def test_a_call_refused_at_the_reservation_tells_of_the_other_calls_press(tmp_path, monkeypatch):
    """Design note 4: call A pressed while B read the Work, then the owner spoke again."""
    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    state, client, db = app.state.app_state, _client(app), app.state.control_db
    chat = state.chat_identity_key("deck-key")

    def other_message_pressed():
        db.reserve_work_action("a" * 40, WORK.work_id, "merge", spoken_by=(chat, "send-a"))
        _hear(state, "no, wait")

    _during_read(monkeypatch, other_message_pressed)
    monkeypatch.setattr("agentdeck.work_actions.recent_press", lambda *a, **k: None)
    answer = _say(client).json()
    assert answer["state"] == "earlier" and "may have been sent" in answer["detail"]
    assert presses == []


def test_a_repeated_call_after_the_words_are_gone_finds_the_press(tmp_path, monkeypatch):
    """Design notes 2 and 3: after a withdrawal or a restart, a repeat tells of the earlier
    press and that it pressed nothing, and never says a withdrawn Merge when ready stands."""
    from agentdeck.web import routes_works

    app, presses = _spoken_app(tmp_path, monkeypatch, _idle)
    real, approval = routes_works.load_work_detail, "offered"

    async def detail(app_, ref, **kw):
        return replace(await real(app_, ref, **kw), approval=approval)

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    state, client = app.state.app_state, _client(app)
    assert _say(client).json()["state"] == "sent"
    approval = "approved"
    state.person_words.clear()
    repeat = _say(client).json()
    assert repeat["state"] == "earlier" and repeat["button"] == "Merge when ready"
    assert "pressed nothing" in repeat["detail"] and "It still stands." in repeat["detail"]
    assert repeat["pressed_at"]
    # The owner pressed Withdraw, then said something that is no plain request.
    approval = "offered"
    _hear(state, "do merge it now")
    assert "does not stand now" in _say(client).json()["detail"]
    assert len(presses) == 1
    # Old enough to be another matter.
    monkeypatch.setattr(routes_works, "SPOKEN_MERGE_S", 0)
    assert _say(client).status_code == 403


def test_a_message_arrives_grants_and_is_resent_once(tmp_path, monkeypatch):
    """Design notes 1 and 2: one order per chat for messages and withdrawals; a resend, also
    after a restart, gives back nothing that was taken back."""
    from agentdeck.state import AppState

    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    state, client = app.state.app_state, _client(app)
    chat = state.chat_identity_key("deck-key")

    def words():
        said = state.person_words.get(chat)
        return said.words if said is not None else None

    def arrive(send_id):
        state.person_message_arrived("deck-key", send_id)

    def accept(send_id, text="merge agentdeck 5"):
        state.person_message_accepted("deck-key", send_id, text)

    _hear(state, "merge agentdeck 5", "send-one")
    assert words() == "merge agentdeck 5"
    # A resend takes back like any message, and grants nothing.
    arrive("send-one")
    assert words() is None
    accept("send-one")
    assert words() is None
    # A resend after a newer message.
    _hear(state, "no, wait")
    arrive("send-one"), accept("send-one")
    assert words() is None
    # Stop between arrival and acceptance, and then a resend.
    arrive("send-two")
    state.withdraw_person_words("deck-key")
    accept("send-two")
    arrive("send-two"), accept("send-two")
    assert words() is None and _say(client).status_code == 403
    # A resend between arrival and acceptance.
    arrive("send-three"), arrive("send-three"), accept("send-three")
    assert words() is None
    # An older message accepted late does not stand over a newer one.
    arrive("send-four"), arrive("send-five"), accept("send-five", "no"), accept("send-four")
    assert words() == "no"
    # Edited text under an older message's id takes back what a newer one said.
    _hear(state, "what is new", "send-old")
    _hear(state, "merge agentdeck 5")
    assert words()
    _hear(state, "no, wait", "send-old")
    assert words() is None
    _hear(state, "no")
    # No id of the page's own: it only takes back.
    arrive(None), accept(None)
    assert words() is None
    # A send that could not be stored grants nothing, and neither does its resend.
    with monkeypatch.context() as broken:
        broken.setattr(state.db, "record_person_send", lambda *a: None)
        _hear(state, "merge agentdeck 5", "send-six")
        assert words() is None
    # The same id again, the write working, over a newer message: nothing stands.
    _hear(state, "no, wait")
    _hear(state, "merge agentdeck 5", "send-six")
    assert words() is None
    # After a restart.
    _hear(state, "merge agentdeck 5", "send-seven")
    again = AppState(db=state.db)
    again.person_message_arrived("deck-key", "send-seven")
    again.person_message_accepted("deck-key", "send-seven", "merge agentdeck 5")
    assert again.person_words == {}
    assert presses == []


def test_a_spoken_merge_of_a_number_two_projects_have_names_the_project(tmp_path, monkeypatch):
    app, presses = _spoken_app(tmp_path, monkeypatch, _ready, cards=2)
    state, client = app.state.app_state, _client(app)
    for words in ("merge 5", "merge games 5"):
        _hear(state, words)
        assert _say(client).status_code == 403, words
    assert presses == []
    _hear(state, "merge agent deck 5")
    assert _say(client).json()["state"] == "sent", "heard as two words"


@pytest.mark.parametrize(
    ("message", "asked"),
    [
        ("Merge 390.", True),
        ("Okay, merge the big-shop 390 now please", True),
        ("Paina merge-nappia big shopin 390", True),
        ("mergeä työ #390:n", True),
        ("Merge eerovil/big-shop#390", True),
        (f"Merge 390\n\n{VOICE_LINE}", True),
        # #4956: Finnish said aloud, as the speech recognition wrote it.
        ("yhdistää 390.", True),
        ("Okay. Yhdistä merketä 390.", True),
        ("Yhdistä työ 390, merge.", True),
        ("Yhdistetään 390", True),
        ("yhdista 390", True),
        ("pitäisikö yhdistää 390", False),
        ("pitäisikö yhdistää 390?", False),
        ("yhdistetäänkö 390", False),
        ("älä yhdistä 390", False),
        ("ei vielä yhdistetä 390", False),
        ("voisitko yhdistää 390", False),
        ("yhdistäisitkö 390", False),
        ("painaisitko mergeä 390", False),
        ("yhdistä 390 kun testit menee läpi", False),
        ("yhdistä 390 ja 391", False),
        ("merkitse 390", False),
        ("Merge 390?", False),
        ("Can you merge 390", False),
        ("Don't merge 390", False),
        ("älä mergeä 390", False),
        ("merge 390 after 391", False),
        ("merge 390 when its tests pass", False),
        ("was 390 merged", False),
        ("merge it", False),
        ("390", False),
        ("merge 3900", False),
        ("merge big-shopper 390", False),
        ('It says "merge 390"', False),
        ("> merge 390", False),
        ("<pasted_content>merge 390</pasted_content>", False),
        ("What is this:\nmerge 390", False),
    ],
)
def test_only_a_plain_request_is_the_owners_word_to_merge(message, asked):
    assert spoken_merge.asks(message, "eerovil/big-shop", 390) is asked


@pytest.mark.parametrize(
    ("reply", "message", "asked"),
    [
        ("Työ 390, Kassan korjaus, on valmis yhdistettäväksi.", "Yhdistä se", True),
        ("Työ 390, Kassan korjaus, on valmis yhdistettäväksi.", "joo, yhdistä", True),
        ("Work 390 is Ready for merge (PR #4012, reviewed 13:26).", "merge", True),
        ("Big-shop 390 is Ready for merge.", "merge it now", True),
        ("Yhdistänkö työn 390, Kassan korjaus?", "kyllä", True),
        ("Yhdistänkö työn 390?", "Joo.", True),
        # The reply names no Work, or two: the number is needed.
        ("", "Yhdistä se", False),
        ("Kaksi työtä odottaa.", "yhdistä se", False),
        ("Työt 390 ja 391 ovat valmiita.", "yhdistä se", False),
        ("Työ 391 on valmis.", "yhdistä se", False),
        # Not a plain yes to merging it.
        ("Työ 390 on valmis yhdistettäväksi. Avaanko sen?", "kyllä", False),
        ("Työ 390 on valmis yhdistettäväksi.", "kyllä", False),
        ("Työ 390 on valmis yhdistettäväksi.", "pitäisikö yhdistää se", False),
        ("Työ 390 on valmis yhdistettäväksi.", "yhdistänkö sen?", False),
        ("Työ 390 on valmis yhdistettäväksi.", "älä yhdistä sitä", False),
        ("Työ 390 on valmis yhdistettäväksi.", "ei", False),
        ("Työ 390 on valmis yhdistettäväksi.", "avaa se", False),
        ("Yhdistänkö työn 390?", "kyllä 391", False),
        # #4956 review: a count or a pull request is no Work; a polite question is a question.
        ("Työ 390 on valmis, 2 testiä ja 4 tarkistusta läpäisty.", "yhdistä se", True),
        ("Työ 390 on valmis. Yhdistänkö PR:n 4012?", "kyllä", False),
        ("Työ 390 on valmis. Yhdistänkö sen?", "kyllä", False),
        ("Työt 390, 391 ja 4 ovat valmiita.", "yhdistä se", False),
        ("Työ 390 on valmis.", "painaisitko mergeä", False),
        ("Työ 390 on valmis.", "yhdistetäänkö se", False),
        ("390 on valmis.", "yhdistä se", False),
        ("Yhdistänkö työn 390? Sano kyllä.", "kyllä", True),
        ("**Yhdistänkö työn 390, valmis klo 13.26?**", "kyllä", True),
        ("Shall I merge big-shop 390?", "yes", True),
        ("Yhdistänkö työn 390 vai odotanko testejä?", "kyllä", False),
        ("Onko työ 390 valmis mergeen?", "kyllä", False),
        ("Työ 390 on valmis. Ajanko testit ennen yhdistämistä?", "kyllä", False),
        ("Yhdistänkö työn 390?", "ok", False),
        ("Yhdistänkö työn 390?", "selvä", False),
    ],
)
def test_a_merge_naming_no_number_means_the_one_work_the_reply_named(reply, message, asked):
    """#4956: the owner answers the chat's reply without saying the number again."""
    works = {390, 391, 4}
    assert (
        spoken_merge.asks(message, "eerovil/big-shop", 390, reply=reply, work_numbers=works)
        is asked
    )


STOCK_REPLY = (
    "Muutos on Acme/varasto#261, ja työ on acme/issues#1829."
)
TWO_WORKS = (
    "Hakuajon työ 1841 kysyy sinulta. Lisäksi Varasto-työn 1829 yhdistäminen odottaa yhä"
    " sinun kyllä-vastaustasi."
)


@pytest.mark.parametrize(
    ("reply", "message", "twin", "asked"),
    [
        # #5113 as it happened: a garbled verb, "you may", the title as heard.
        (STOCK_REPLY, "voit merkittää se varastomuutoksen.", False, True),
        (TWO_WORKS, "yhdistä se varastatyö.", False, True),
        (STOCK_REPLY, "mergettää varaston", False, True),
        (STOCK_REPLY, "yhdistä varasto-työ", False, True),
        # The reply named several Works: a title word must pick this one alone (review 3).
        (TWO_WORKS, "yhdistä se", False, False),
        (TWO_WORKS, "yhdistä se varastatyö", True, False),
        (TWO_WORKS, "kyllä", False, False),
        # A word of no title, one that changes the ask, or the title before the verb.
        (STOCK_REPLY, "yhdistä se kassatyö", False, False),
        (STOCK_REPLY, "yhdistä varasto kun testit menee läpi", False, False),
        (STOCK_REPLY, "merkitse varasto", False, False),
        (STOCK_REPLY, "voisitko yhdistää varaston", False, False),
        (STOCK_REPLY, "varasto yhdistä", False, False),
    ],
)
def test_a_garbled_merge_of_the_work_by_its_title_is_heard(reply, message, twin, asked):
    """#5113: a product-import merge took four tries; these are its words. ``twin``: another
    Work the reply named has "Varasto" in its title too."""
    said = spoken_merge.asks(
        message,
        "acme/issues",
        1829,
        reply=reply,
        work_numbers={1829, 1841, 261},
        projects={"acme/issues", "eerovil/agentdeck"},
        title="Varasto: import products from another purchase order",
        titles={
            261: ["Kassa: refunds"],
            1841: ["Varasto: nightly search" if twin else "Hakuajo: nightly search"],
        },
    )
    assert said is asked


def test_a_title_word_that_stops_the_ask_counts_for_nothing():
    """#5113 helper checks: "Stop" in a title is no stand-in, and a reply naming two Works
    needs a title word that picks this one."""

    def why(message, title="Varasto: stop the import"):
        return spoken_merge.refusal(
            message, "eerovil/shop", 390, reply="Työ 390 ja työ 391 odottavat.",
            work_numbers={390, 391}, title=title, titles={391: ["Kassa refunds"]},
        )

    assert why("yhdistä se varasto") == ""
    assert "'stop'" in why("yhdistä se varasto stop")
    assert "'sitten'" in why("yhdistä se varasto sitten")
    assert "named several Works" in why("yhdistä se")
    # Second helper run: inflected stop words, a stop word said, "voisit", look-alike words.
    assert "'stopping'" in why("yhdistä se stopping varasto", "Varasto: stopping import")
    assert "'ilman'" in why("yhdistä se ilman varasto", "Varasto ilma: x")
    assert "'voisit'" in why("voisit yhdistää se varasto")
    for word in ("varastoitu", "varastotoimitus"):
        assert repr(word) in why(f"yhdistä se varasto {word}"), word
    assert why("yhdistä se varastoa") == ""
    # A word both a filler and a title's ("Work", "Button") picks nothing.
    assert "named several Works" in why("yhdistä se work", "Work button")
    # A one-shot ``others`` is read as often as a list.
    assert spoken_merge.refusal(
        "yhdistä se", "eerovil/shop", 390, others=iter(["acme/shop"]), reply="Työ 390 valmis."
    )


def test_release_words_ask_only_for_an_epic_the_deck_releases():
    """#5261 review r-25b7f64b06a8: "release"/"julkaise" press an epic's Release, never an
    ordinary Work's Merge, with every check a word for merge has."""

    def why(message, release=True, reply=""):
        return spoken_merge.refusal(
            message, "eerovil/agentdeck", 5, reply=reply, work_numbers={5, 6}, release=release
        )

    for said in ("Release agentdeck 5", "julkaise 5", "release", "julkaise se", "merge 5"):
        bare = not any(c.isdigit() for c in said)
        reply = "Epic agentdeck 5 is ready to release." if bare else ""
        assert why(said, reply=reply) == "", said
    assert why("Release agentdeck 5", release=False) == "it has no word for merge"
    assert why("julkaise se", release=False, reply="Työ 5 on valmis.") == "it has no word for merge"
    for said in ("don't release 5", "älä julkaise 5", "release 5 tomorrow", "release 5 6"):
        assert why(said), said
    assert why("release", reply="Työt 5 ja 6 odottavat.")  # the reply named two Works
    # A bare yes answers "Julkaisenko työn 5?" only for such an epic.
    asked = "Epic 5 is green. Julkaisenko työn 5?"
    assert why("kyllä", reply=asked) == ""
    assert "bare yes" in why("kyllä", release=False, reply=asked)
    assert why("yes", reply="Shall I release agentdeck 5?") == ""


def test_a_title_word_never_turns_a_no_or_a_maybe_into_a_yes():
    """#5113 review: a negation, a modal, an "if", a time or any word before the word for
    merge refuses even when the title has it (review 3: "Avoid duplicate imports"); with a
    number said no title word counts (review 4: "merge 390 tomorrow")."""
    for title, message in [
        ("Cannot merge pending changes", "cannot merge 390"),
        ("Voisit lisätä haun", "voisit yhdistää 390"),
        ("Älä tallenna tyhjää", "älä yhdistä 390"),
        ("Ei tuplatilauksia", "ei yhdistä 390"),
        ("If stock runs out", "merge 390 if stock"),
        ("Should retry imports", "should merge 390"),
        ("Avoid duplicate imports", "avoid merge 390"),
        ("Avoid duplicate imports", "avoid duplicate merge 390"),
        ("Avoid duplicate imports", "ok voit merge 390 duplicate imports"),
        ("Tomorrow reminders", "merge 390 tomorrow"),
        ("Huomenna: muistutukset", "yhdistä 390 huomenna"),
        ("Varasto: import", "merge 390 varasto"),
    ]:
        assert spoken_merge.refusal(message, "eerovil/shop", 390, title=title), message

    def alone(message, title):
        return spoken_merge.refusal(
            message, "eerovil/shop", 390, reply="Työ 390 on valmis.", work_numbers={390},
            title=title,
        )

    # Without a number: one word of the title's lead name, ending the message.
    assert alone("ok voit merge varasto", "Varasto: duplicate imports") == ""
    assert alone("yhdistä se varastotyö", "Varasto: duplicate imports") == ""
    assert alone("merge varasto", "Varasto import") == ""
    for message, title in [
        ("merge tomorrow", "Tomorrow reminders"),
        ("yhdistä huomenna", "Huomenna: muistutukset"),
        ("merge varasto import", "Varasto import"),
        ("merge import", "Varasto import"),
        ("merge duplicate", "Varasto: duplicate imports"),
        ("merge imports", "Avoid duplicate imports"),
        ("merge varasto tomorrow", "Varasto: tomorrow reminders"),
        ("merge varasto varasto", "Varasto: x"),
        ("varasto merge", "Varasto: x"),
    ]:
        assert alone(message, title), message


def test_every_work_the_reply_named_counts_with_its_title():
    """#5113 review 3: "acme/issues#391 ja 392" names 392 too, and a number said once with a
    project may still be any project's Work of it, so a title word that fits any of theirs
    picks nothing."""

    def asks(message, titles):
        return spoken_merge.asks(
            message,
            "acme/shop",
            390,
            reply="Valmiina acme/shop#390, acme/issues#391 ja 392.",
            work_numbers={390, 391, 392},
            projects={"acme/shop", "acme/issues", "acme/robot"},
            title="Varasto sync",
            titles=titles,
        )

    assert not asks("yhdistä se", {391: ["Kassa"], 392: ["Haku"]})
    assert asks("yhdistä se varasto", {391: ["Kassa"], 392: ["Haku"]})
    assert not asks("yhdistä se varasto", {391: ["Kassa"], 392: ["Varasto import"]})
    assert not asks("yhdistä se varasto", {391: ["Kassa", "Varasto robot"], 392: ["Haku"]})


def test_lost_umlauts_count():
    """Second helper run: speech recognition's "kylla" and "tyon" are the same words."""
    reply = "Yhdistänkö työn 390?"
    assert spoken_merge.asks("kylla", "eerovil/shop", 390, reply=reply)
    assert spoken_merge.asks("yhdista se tyon", "eerovil/shop", 390, reply=reply)


def test_a_refusal_says_why():
    def why(message, reply=""):
        return spoken_merge.refusal(message, "eerovil/big-shop", 390, reply=reply)

    assert why("merge 390") == ""
    assert "question" in why("Merge 390?") and "'voisitko'" in why("voisitko yhdistää 390")
    assert "no reply in the 15 minutes" in why("yhdistä se")
    assert "named no such Work" in why("yhdistä se", reply="Työ 391 on valmis.")
    assert "another number (391)" in why("merge 390 ja 391")
    assert "no word for merge" in why("390")
    assert "'kun', 'testit'" in why("yhdistä 390 kun testit")


def test_a_reply_naming_a_number_two_projects_have_names_the_project():
    def asks(reply):
        return spoken_merge.asks(
            "yhdistä se", "eerovil/shop", 390, others=["eerovil/games"], reply=reply
        )

    assert not asks("Work 390 is ready for merge") and asks("shop 390 is ready for merge")
    assert not asks("shop 390 ja games 390 ovat valmiita.")


def test_a_spoken_merge_naming_no_number_needs_the_chats_recent_reply(tmp_path, monkeypatch):
    """#4956: "yhdistä se" presses the Work the deck chat's reply just before it named."""
    from types import SimpleNamespace

    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    state, client = app.state.app_state, _client(app)

    def replied(text, ago=timedelta(seconds=30)):
        state.sessions["deck-key"] = SimpleNamespace(
            last_role="agent", last_text=text, last_message_at=datetime.now(UTC) - ago
        )

    replied("Työ 5 on valmis yhdistettäväksi.", ago=timedelta(minutes=20))
    _hear(state, "yhdistä se")
    assert _say(client).status_code == 403, "an old reply names nothing"
    replied("Työ 6 on valmis yhdistettäväksi.")
    _hear(state, "yhdistä se")
    assert _say(client).status_code == 403, "the reply named another Work"
    state.sessions["deck-key"] = SimpleNamespace(
        last_role="user", last_text="Työ 5 on valmis.", last_message_at=datetime.now(UTC)
    )
    _hear(state, "yhdistä se")
    assert _say(client).status_code == 403, "the newest message was not the reply"
    assert presses == []
    replied("Työ 5 on valmis yhdistettäväksi.")
    _hear(state, "yhdistä se kassatyö")
    refused = _say(client)
    assert refused.status_code == 403 and "'kassatyö'" in refused.text, "names no title word"
    assert "title in Finnish" in refused.text
    replied("Työ 5 on valmis yhdistettäväksi.")
    # #5113: the Work's title as heard, and speech recognition's "mergettää".
    holder_title = _say(client).json()["title"]
    _hear(state, f"voit merkittää se {holder_title.casefold()}työ")
    assert _say(client).json()["state"] == "sent"
    assert presses == [(WORK.work_id, False)]


def _two_named(app, titles):
    """The overview lists Work 5 and Work 6 under ``titles`` (a dict the test may change),
    and the deck chat's reply just before names both."""
    from types import SimpleNamespace

    from agentdeck.web import routes_works
    from agentdeck.web.work_view import WorkDetail

    current = app.state.work_overview.current

    async def two(*, wait=0.0):
        cards = (await current(wait=wait)).cards
        five = replace(cards[0], title=titles[5])
        six = replace(cards[0], work_id=cards[0].work_id.replace("#5", "#6"), title=titles[6])
        return SimpleNamespace(cards=(five, six))

    async def detail(_app, ref, **_kw):
        card = (await two()).cards[ref.number - 5]
        return WorkDetail(card=card, workspace=None, chats=(), verifications=())

    app.state.work_overview.current = two
    app.state.app_state.sessions["deck-key"] = SimpleNamespace(
        last_role="agent",
        last_text="Työ 6 kysyy sinulta. Työ 5 odottaa yhdistämistä.",
        last_message_at=datetime.now(UTC) - timedelta(seconds=30),
    )
    return detail, routes_works


def test_yhdista_se_after_a_reply_naming_two_works_needs_a_title_word(tmp_path, monkeypatch):
    """#5113 review 3: after a reply naming two Works, a bare "yhdistä se" presses nothing and
    says why; a word of this Work's title alone picks it, and the route's check and the
    press's second check agree on it (helper check: the second once crashed)."""
    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    state, client = app.state.app_state, _client(app)
    detail, routes_works = _two_named(app, {5: "Varasto import", 6: "Kassa refunds"})
    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    _hear(state, "yhdistä se")
    refused = _say(client)
    assert refused.status_code == 403 and "named several Works" in refused.text
    _hear(state, "yhdistä se varastatyö")
    assert _say(client).json()["state"] == "sent"
    assert presses == [(WORK.work_id, False)]


def test_one_spoken_message_presses_one_work(tmp_path, monkeypatch):
    """#5113 review: the same message, read again after the titles moved, presses no second
    Work; nor does a title word that fits both Works the reply named."""
    app, presses = _spoken_app(tmp_path, monkeypatch, _ready)
    state, client = app.state.app_state, _client(app)
    titles = {5: "Varasto import", 6: "Varasto sync"}
    detail, routes_works = _two_named(app, titles)
    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    _hear(state, "yhdistä se varasto")
    assert _say(client).status_code == 403, "the title word fits both"
    titles[6] = "Kassa refunds"
    _hear(state, "yhdistä se varasto")
    assert _say(client).json()["state"] == "sent"
    titles.update({5: "Kassa refunds", 6: "Varasto sync"})
    again = _say(client, work="agentdeck#6")
    assert again.status_code == 409 and "already pressed" in again.text, again.text
    assert presses == [(WORK.work_id, False)]


def test_a_project_with_a_namesake_is_named_with_its_owner():
    def asks(message):
        return spoken_merge.asks(message, "eerovil/shop", 390, others=["acme/shop"])

    assert not asks("merge shop 390") and not asks("merge acme shop 390")
    assert asks("merge eerovil shop 390")


def test_ship_now_is_offered_at_findings_and_ships_through_the_router(tmp_path, monkeypatch):
    """#4212: Ship now, fix later shows inline beside the headline only on a Work the deck
    releases whose open pull request stands at review findings, and the press is the router's
    ``ship_now`` for each of them, answered with the findings left to this Work."""
    from agentdeck.web import routes_works
    from agentdeck.web.work_view import WorkDetail, render_work_sections
    from agentdeck.work_router import AgainRefused

    app, _gh, _holder = _route_app(tmp_path, monkeypatch, _idle)
    card = _idle()

    def status(**extra):
        detail = WorkDetail(card=card, workspace=None, chats=(), verifications=(), **extra)
        return dict(render_work_sections(app.state.templates, detail))["status"]

    offered = status(shippable=("eerovil/agentdeck#7",), deck_release=True)
    assert "data-work-ship-now" in offered and 'value="ship_now"' in offered
    assert 'hx-confirm="Ship this Work as it is?' in offered
    assert "data-work-ship-now" not in status(shippable=("eerovil/agentdeck#7",))
    assert "data-work-ship-now" not in status(deck_release=True)
    # D10: the confirm quotes the findings' first line, and posts the head it showed them
    # at; D12: a shipped pull request says so on its Work's page, and the status redraws live
    # when that record appears.
    quoted = status(
        shippable=("eerovil/agentdeck#7",),
        deck_release=True,
        ship_findings=(("eerovil/agentdeck#7", "1. <a>"),),
    )
    assert "The findings start: eerovil/agentdeck#7: 1. &lt;a&gt;" in quoted
    assert f'name="confirmed" value="eerovil/agentdeck#7@{HEAD}"' in quoted
    # Every pull request it would ship is named with its own findings (#4212 review).
    from agentdeck.work_actions import ship_now_control

    two = SimpleNamespace(
        outputs=(
            SimpleNamespace(repository="a/b", number=1, head="1" * 40),
            SimpleNamespace(repository="a/b", number=2, head="2" * 40),
        ),
    )
    both = ship_now_control(two, True, ("a/b#1", "a/b#2"), (("a/b#1", "1. leaks a token"),))
    assert "It ships 2 pull requests with their findings:\n- a/b#1: 1. leaks a token\n" in (
        both.confirm
    )
    assert "- a/b#2: its findings kept no words" in both.confirm
    assert both.confirmed == f"a/b#1@{'1' * 40} a/b#2@{'2' * 40}"
    landed = status(shipped=("eerovil/agentdeck#7",))
    assert 'data-work-shipped="eerovil/agentdeck#7"' in landed
    assert "with its review findings, fixed next in this Work" in landed
    assert "data-work-shipped" not in offered
    from agentdeck.web.work_view import SECTION_INPUTS, _shipped_of

    before = WorkDetail(card=card, workspace=None, chats=(), verifications=())
    after = WorkDetail(
        card=card, workspace=None, chats=(), verifications=(), shipped=("a/b#9",)
    )
    assert SECTION_INPUTS["status"](before, "") != SECTION_INPUTS["status"](after, "")
    ref = SimpleNamespace(repository="a/b", number=7, work_id="github_issue:a/b#7")
    reader = SimpleNamespace(
        shipped_by_work=lambda work: (
            [
                SimpleNamespace(pull="a/b#9", work="a/b#7", fix=""),
                # #4797: the owner left this one's findings as shipped; no fix comes.
                SimpleNamespace(pull="a/b#8", work="a/b#7", fix="declined"),
            ]
            if work == "a/b#7"
            else []
        )
    )
    assert _shipped_of(reader, ref) == ("a/b#9",)
    # #4585: one shipped in an earlier round of the Work is not this round's line.
    earlier = SimpleNamespace(earlier_outputs=(SimpleNamespace(repository="a/b", number=9),))
    assert _shipped_of(reader, ref, earlier) == ()
    assert _shipped_of(SimpleNamespace(), ref) == ()
    # A press refused after it passed the head offers Ship now again, quoting the findings
    # at the head it passed (a base update carried the pass to the live one), until marked.
    from agentdeck.review_history import ACCEPTED, FINDINGS, PASS, SHIP_NOTE, ReviewEvent
    from agentdeck.web.work_view import _ship_findings, _shippable

    old, mid, new = "1" * 40, "3" * 40, "2" * 40
    events = [
        ReviewEvent("a/b#9", old, 1.0, FINDINGS, "f", {"text": "1. off"}, 0),
        ReviewEvent("a/b#9", old, 2.0, ACCEPTED, "a", {"note": SHIP_NOTE}, 1),
        ReviewEvent("a/b#9", mid, 3.0, PASS, "c", {"note": SHIP_NOTE, "carried_from": old}, 2),
        ReviewEvent("a/b#9", new, 4.0, PASS, "d", {"note": SHIP_NOTE, "carried_from": mid}, 3),
    ]
    marked: set[str] = set()
    shown = SimpleNamespace(
        outputs=(SimpleNamespace(repository="a/b", number=9, head=new, is_open=True),)
    )
    snapshot = SimpleNamespace(
        review_events={"a/b#9": events},
        state=SimpleNamespace(ship_unfinished=lambda pull, head: head not in marked),
    )
    assert _shippable(snapshot, shown) == ("a/b#9",)
    assert _ship_findings(snapshot, shown, ("a/b#9",)) == (("a/b#9", "1. off"),)
    marked.add(old)
    assert _shippable(snapshot, shown) == ()
    events[1:] = [ReviewEvent("a/b#9", new, 3.0, ACCEPTED, "a", {"note": "keep it"}, 1)]
    marked.clear()
    assert _shippable(snapshot, shown) == ()  # an owner's own acceptance is no Ship now
    # A fix pushed on top of the findings, still in review or not yet asked about: the
    # reviewed commit is offered at its own head, to ship in a pull request of its own
    # (#4212 review), until this Work shipped it; never once the fix has a verdict.
    from agentdeck.review_history import ASKED

    events[:] = [
        ReviewEvent("a/b#9", old, 1.0, FINDINGS, "f", {"text": "1. off"}, 0),
        ReviewEvent("a/b#9", new, 2.0, ASKED, "n", {}, 1),
    ]
    records: list[SimpleNamespace] = []
    split = SimpleNamespace(
        work_id="github_issue:a/b#7",
        outputs=(SimpleNamespace(repository="a/b", number=9, head=new, is_open=True),),
    )
    snapshot.state.shipped_by_work = lambda work: records if work == "a/b#7" else []
    assert _shippable(snapshot, split) == (f"a/b#9@{old}",)
    assert _ship_findings(snapshot, split, (f"a/b#9@{old}",)) == (("a/b#9", "1. off"),)
    button = ship_now_control(
        SimpleNamespace(outputs=split.outputs), True, (f"a/b#9@{old}",),
        (("a/b#9", "1. off"),),
    )
    assert button.confirmed == f"a/b#9@{old}"
    assert f"a/b#9 (at {old[:12]}, in a new pull request; the fix stays in a/b#9)" in (
        button.confirm
    )
    records.append(SimpleNamespace(pull="a/b#20", head=old, shipped=1.0))
    assert _shippable(snapshot, split) == ()
    records.clear()
    events.append(ReviewEvent("a/b#9", new, 3.0, PASS, "p", {}, 2))
    assert _shippable(snapshot, split) == ()

    shipped: list[tuple[str, int]] = []

    class Router:
        enabled = True

        async def ship_now(self, repository, number, head=""):
            shipped.append((repository, number, head))
            if len(shipped) == 1:
                raise AgainRefused("eerovil/agentdeck#9 moved past cccccccccccc")
            if len(shipped) == 3:
                return {"head": "a" * 40, "state": "running", "outcome": "still running"}
            return {"head": "a" * 40, "outcome": "review pass recorded"}

    class Release:
        def handles(self, work_id):
            return True

    app.state.work_router = Router()
    app.state.work_release = Release()
    real = routes_works.load_work_detail
    holder = {"shippable": ()}

    async def detail(app_, ref, **kw):
        return replace(
            await real(app_, ref, **kw), shippable=holder["shippable"], deck_release=True
        )

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    client = _client(app)
    nothing = _post(client, "ship_now", "press-0001")
    assert nothing.status_code == 409 and "no open pull request stands" in nothing.text
    assert shipped == []
    holder["shippable"] = ("eerovil/agentdeck#7",)
    # A press whose confirm showed none of it, or another head, ships nothing (#4212 review).
    unshown = _post(client, "ship_now", "press-0004")
    assert unshown.status_code == 409 and "changed since the page showed them" in unshown.text
    stale = _post(client, "ship_now", "press-0005", confirmed=f"eerovil/agentdeck#7@{'d' * 40}")
    assert stale.status_code == 409 and shipped == []
    shown = f"eerovil/agentdeck#7@{HEAD}"
    refused = _post(client, "ship_now", "press-0002", confirmed=shown)
    assert refused.status_code == 409 and "moved past" in refused.text
    done = _post(client, "ship_now", "press-0003", confirmed=shown)
    assert done.status_code == 200 and "this Work then fixes its findings" in done.text
    assert shipped == [("eerovil/agentdeck", 7, HEAD)] * 2
    # A press still running past the wait reads as under way, not shipped (#4558), and is a
    # real second press straight after the first: the recent-press guard lets Ship now
    # through, as the merge service joins a running press (#4559 review). The same press id
    # sent again still writes nothing.
    from agentdeck import work_actions

    slow = _post(client, "ship_now", "press-0006", confirmed=shown)
    assert slow.status_code == 200 and "is under way" in slow.text, slow.text
    assert "this Work then fixes its findings" not in slow.text
    calls = len(shipped)
    replay = _post(client, "ship_now", "press-0006", confirmed=shown)
    assert len(shipped) == calls, replay.text
    # With a second pull request left, it is named as not started and not pressed (#4559).
    import asyncio

    shipped.clear()
    shipped.append("refused already")
    shipped.append("shipped already")
    step = work_actions.Step(
        "deck_ship_now",
        "eerovil/agentdeck",
        3,
        pulls=(f"eerovil/agentdeck#7@{HEAD}", f"eerovil/agentdeck#8@{'d' * 40}"),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(work_router=Router())))
    outcome, receipt = asyncio.run(routes_works._write(request, step, "Ship now", "press-0007"))
    assert outcome == "done" and "Ship now of eerovil/agentdeck#7 is under way" in receipt
    assert "Not started yet: eerovil/agentdeck#8" in receipt
    assert shipped[2:] == [("eerovil/agentdeck", 7, HEAD)]
    # Shipped, then refused: the first refusal stops the rest, as the API does (#4559 review).

    class Stops:
        async def ship_now(self, repository, number, head=""):
            shipped.append(number)
            if number == 8:
                raise AgainRefused("its review has not come back with findings")
            return {"head": head, "outcome": "review pass recorded"}

    shipped.clear()
    three = replace(step, pulls=(*step.pulls, f"eerovil/agentdeck#9@{'e' * 40}"))
    request.app.state.work_router = Stops()
    outcome, receipt = asyncio.run(routes_works._write(request, three, "Ship now", "press-0008"))
    assert outcome == "done" and shipped == [7, 8], receipt
    assert "eerovil/agentdeck#8 not shipped" in receipt
    assert "Not started: eerovil/agentdeck#9" in receipt


def test_a_merge_the_work_no_longer_offers_writes_nothing(tmp_path, monkeypatch):
    app, gh, _ = _merge_app(tmp_path, monkeypatch)
    from agentdeck.web import routes_works

    async def moved(_app, ref, **_kw):
        from agentdeck.web.work_view import WorkDetail

        return WorkDetail(card=_idle(), workspace=None, chats=(), verifications=())

    monkeypatch.setattr(routes_works, "load_work_detail", moved)

    response = _post(_client(app), "merge")

    assert response.status_code == 409 and "not offered" in response.text
    assert app.state.control_db.load_work_actions(WORK.work_id) == ()
    assert gh.calls == []


def test_the_work_page_shows_the_controls_and_the_last_press(tmp_path, monkeypatch):
    app, _gh, _ = _closable_app(tmp_path, monkeypatch)
    from agentdeck.web.work_view import WorkDetail, render_work_sections

    client = _client(app)
    _post(client, "close")
    (press,) = app.state.control_db.load_work_actions(WORK.work_id)
    detail = WorkDetail(card=_unstarted(), workspace=None, chats=(), verifications=(),
                        last_action=press)

    status = dict(render_work_sections(app.state.templates, detail))["status"]

    assert f'hx-post="{URL}"' in status and 'value="close"' in status
    assert 'hx-confirm="Close this Work' in status
    assert 'data-work-last-action="close"' in status and f"Closed {ISSUE}" in status
    # Nothing on the page copies or opens GitHub.
    assert "data-github-handoff" not in status and "new_comment_field" not in status


def test_the_work_page_shows_merge_when_ready_then_approved_then_cleared(
    tmp_path, monkeypatch
):
    """#3320: inline beside the headline, and one line once a changed diff cleared it."""
    app, _gh, _ = _closable_app(tmp_path, monkeypatch)
    from agentdeck.web.work_view import WorkDetail, render_work_sections

    card = _idle()

    def status(**extra):
        detail = WorkDetail(card=card, workspace=None, chats=(), verifications=(), **extra)
        return dict(render_work_sections(app.state.templates, detail))["status"]

    offered = status(approval="offered")
    assert 'value="approve_merge"' in offered and 'hx-confirm="Approve merging' in offered
    assert "data-work-merge-approved" not in offered
    approved = status(approval="approved")
    assert "data-work-merge-approved" in approved and 'value="withdraw_merge"' in approved
    # #3869: what an armed press waits for stays in sight after another press, once.
    from agentdeck.web.work_view import render_changed_sections

    waits = {"approval": "approved", "approval_waits": "Merge armed: now x."}
    after_star = status(last_action=_press("star", ago_s=10), **waits)
    assert 'data-work-merge-armed>Merge armed: now x.</p>' in after_star
    after_merge = status(last_action=_press("merge", ago_s=10), **waits)
    assert after_merge.count("Merge armed: now x.") == 1, "the receipt says it already"
    # Only the wait moved: the live page renders the status again (#3869 review).
    detail = WorkDetail(card=card, workspace=None, chats=(), verifications=(), **waits)
    before = render_changed_sections(app.state.templates, detail, previous={})
    moved = replace(detail, approval_waits="Merge armed: now y.")
    after = render_changed_sections(app.state.templates, moved, previous=before)
    assert "now y." in after["status"][1]
    # #3880: a review waiting on the agent's pre-review checklist says so, and moves live.
    held = "Pre-review: waiting for the agent to go through its checklist on o/r#9."
    assert f"data-work-pre-review>{held}</p>" in status(pre_review_waits=held)
    released = render_changed_sections(
        app.state.templates, replace(detail, pre_review_waits=held), previous=before
    )
    assert held in released["status"][1]
    # #4172: a Work held by a pull request outside the repository that merges on its own.
    why = "o/robot merges on its own, but this Work also has a pull request in o/store"
    assert f"data-work-merge-reason>{why}</p>" in status(approval="offered", approval_reason=why)
    assert "data-work-merge-reason" not in status(approval_reason=why)
    from types import SimpleNamespace

    from agentdeck.web.work_view import _shown_pulls

    rows = (OutputFact("u", "O/Robot", 2, "registered", state="open", draft=True),)
    assert _shown_pulls(SimpleNamespace(outputs=rows)) == [("o/robot#2", "open", True)]
    held_live = render_changed_sections(
        app.state.templates, replace(detail, approval="offered", approval_reason=why),
        previous=before,
    )
    assert why in held_live["status"][1], "the reason moves live with the release's read"
    cleared = status(approval="offered", approval_cleared="Merge approval cleared: x changed.")
    assert "data-work-merge-cleared" in cleared and "x changed." in cleared
    assert "approve_merge" not in status()


# --- in the browser ------------------------------------------------------------------------------


def _retry_app(tmp_path, monkeypatch):
    """A real Needs retry Work: its worker chat stopped, and nothing restarts it by itself."""
    from test_work_ui import WORK as UI_WORK
    from test_work_ui import _add, _app, _attention, _insight

    from agentdeck.web import routes_works

    app = _app(tmp_path)
    worker = _add(app, "claude_code:test:worker", UI_WORK, title="Worker chat")
    _attention(app, _insight(worker, "stalled"))
    monkeypatch.setattr(routes_works.shutil, "which", lambda name: "/usr/bin/gh")
    gh = _Gh()
    monkeypatch.setattr(gh_cli, "run_once", gh)
    return app, gh, worker


async def _no_overflow(page, width: int, scope: str = "main") -> None:
    overflow = await page.evaluate(
        # A wide front page's board scrolls sideways (#5131): a column's content is held to its
        # column, and a column to the screen only through the board, which must fit.
        """([w, scope]) => [...document.querySelectorAll(scope + ' *')].filter(node => {
            if (!node.getClientRects().length) return false;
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
async def test_a_work_chat_presses_its_works_button_on_a_phone_not_beside_the_work(
    tmp_path, monkeypatch
):
    """#2972: on a phone the chat's Work buttons sit under its chips, and a press answers in
    their own slot. On a desktop, where the Work column beside the chat offers the same
    buttons, the chat shows none."""
    from conftest import async_playwright
    from test_web import _live_server

    app, _work, worker, _manual, _card = _retry_chat_app(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    screenshot_dir = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": 390, "height": 760},
                                      service_workers="block")
        await page.goto(base + f"/sessions/{worker}")
        row = page.locator("[data-session-work-actions]")
        hide = row.locator('button[data-front-action="hide"]')
        await hide.wait_for()
        await _no_overflow(page, 390, "#session-action-bar")
        if screenshot_dir:
            await page.locator("#session-action-bar").screenshot(
                path=str(Path(screenshot_dir) / "issue-2972-chat-work-actions-390.png")
            )
        await hide.click()
        await row.locator(".work-action-result").get_by_text("Hidden").wait_for()

        desk = await browser.new_page(viewport={"width": 1440, "height": 900},
                                      service_workers="block")
        await desk.goto(base + f"/sessions/{worker}")
        await desk.locator(".front-columns > .work-column .work-main").wait_for()
        assert not await desk.locator("[data-session-work-actions]").is_visible()
        await browser.close()

    assert list(app.state.control_db.hidden_works()) == [_work.work_id]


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

    app, gh, _worker = _retry_app(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(viewport={"width": width, "height": 700},
                                      service_workers="block")
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/")
        row = page.locator(f'#works-needs_retry [data-work-id="{UI_WORK.work_id}"]')
        await row.wait_for()
        await page.wait_for_function("() => window.__sseOpen === true")
        assert await row.locator("[data-front-action], form").count() == 0
        assert await row.get_attribute("data-op-category") == "needs_retry"
        group = page.locator('#works-needs_retry [data-front-group="needs_retry"]')
        assert "Needs retry" in await group.text_content()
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
            "`#works-needs_retry [data-work-id=\"${id}\"]`);"
            " return el && !el.__before && el.dataset.workRev !== rev; }",
            arg=[UI_WORK.work_id, before],
        )
        group = page.locator('#works-needs_retry [data-front-group="needs_retry"]')
        assert await group.count() == 1
        assert gh.calls == []
        await browser.close()


def _retry_chat_app(tmp_path, monkeypatch):
    """``_retry_app`` with one chat its Work owns and one no Work owns (#2972)."""
    from test_work_ui import WORK as UI_WORK
    from test_work_ui import _add

    app, gh, worker = _retry_app(tmp_path, monkeypatch)
    manual = _add(app, "claude_code:test:manual")
    return app, UI_WORK, worker, manual, gh


@pytest.mark.asyncio
async def test_a_work_chat_shows_its_works_buttons_under_the_chips(tmp_path, monkeypatch):
    """#2972: a chat its Work owns offers that Work's buttons under the Issue/PR chips, posting
    to the Work's own route, with its own answer slot; a chat no Work owns offers none."""
    app, work, worker, manual, _card = _retry_chat_app(tmp_path, monkeypatch)
    await app.state.work_overview.refresh()
    client = _client(app)

    page = client.get(f"/sessions/{worker}").text
    row = page.split('id="session-action-bar"', 1)[1].split("data-session-work-actions", 1)[1]
    assert f'hx-post="{work_href(work.work_id)}/visibility"' in row
    assert 'data-front-action="hide"' in row and 'data-front-action="pause"' not in row
    assert 'class="work-action-result"' in row
    # The header already links up to the Work, so Inspect is not repeated here.
    assert 'data-front-action="inspect"' not in row
    assert "data-session-work-actions" not in client.get(f"/sessions/{manual}").text
    # The press answers like it does on the Work page.
    assert "data-work-action" in row and 'hx-target="next .work-action-result"' in row


def test_a_work_chat_adds_nothing_before_the_works_are_read(tmp_path, monkeypatch):
    """Read from the front page's snapshot alone: before the first one, the chat is as it was."""
    app, _work, worker, _manual, _card = _retry_chat_app(tmp_path, monkeypatch)
    assert "data-session-work-actions" not in _client(app).get(f"/sessions/{worker}").text


def test_chat_work_actions_drops_links_to_the_same_chat(tmp_path):
    from types import SimpleNamespace

    from agentdeck.web import work_view
    from agentdeck.work_actions import ActionButton

    card = SimpleNamespace(work_id="w", href="/works/w")
    overview = SimpleNamespace(cards=(card,), front=SimpleNamespace(hidden=()))
    app = SimpleNamespace(state=SimpleNamespace(work_overview=SimpleNamespace(overview=overview)))
    offered = (
        ActionButton("open", "Open", "/chats/c1?work=w"),
        ActionButton("open", "Open", "/chats/other"),
        ActionButton("inspect", "Inspect", "/works/w"),
        ActionButton("close", "Close issue"),
    )
    stub = SimpleNamespace(where_href="")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(work_view, "work_status", lambda _card: stub)
        patch.setattr(work_view, "waiting_story", lambda *_a: None)
        patch.setattr(work_view, "operator_attention", lambda *_a: object())
        patch.setattr(work_view, "buttons", lambda *_a, **_k: offered)
        named, shown = work_view.chat_work_actions(app, "w", ("/chats/c1", "/sessions/k"))
        app.state.work_overview.overview = SimpleNamespace(
            cards=(card,), front=SimpleNamespace(hidden=(SimpleNamespace(card=card),))
        )
        _, when_hidden = work_view.chat_work_actions(app, "w", ())
        assert work_view.chat_work_actions(app, "missing", ()) == (None, ())
        assert work_view.chat_work_actions(app, None, ()) == (None, ())

    assert named is card
    assert [(b.action, b.href) for b in shown] == [
        ("open", "/chats/other"), ("close", "")
    ]
    assert [b.action for b in when_hidden][-1:] == ["unhide"]


# --- a press acted on reads in the past tense (#2460) -------------------------------------------


def test_a_merge_press_reads_as_done_once_the_work_merged():
    """issues#485: a press's receipt reads in the past tense once it was acted on."""
    from agentdeck.web.work_view import WorkDetail

    merge = _press("merge", ago_s=3000)
    open_ = WorkDetail(_idle(), None, (), (), last_action=merge)
    merged = WorkDetail(_idle(rows={PR.lower(): _row("merged")}), None, (), (), last_action=merge)

    assert open_.last_action_followed == ""
    assert merged.last_action_followed == "Merge asked; merged"
    # #3869: while the press stands, its receipt says what it waits for now, not what held it
    # when pressed; the merge still reads as done.
    line = "Merge armed: it merges with no second press once nothing holds it. Now: x."
    armed = WorkDetail(
        _idle(), None, (), (), last_action=merge, approval="approved", approval_waits=line
    )
    assert armed.last_action_followed == line
    assert replace(armed, card=merged.card).last_action_followed == "Merge asked; merged"
    when_ready = replace(armed, last_action=_press("approve_merge", ago_s=60))
    assert when_ready.last_action_followed == line
    assert replace(armed, approval="offered").last_action_followed == ""


def test_a_spoken_merge_of_an_epic_presses_its_release(tmp_path, monkeypatch):
    """#5261: on an ``epic-branch`` epic the deck releases, the owner's "merge" or "release"
    presses Release, whose pull requests are registered to the epic's own chat."""
    from agentdeck import epic_branch, epic_release_press, work_keeper, work_start
    from agentdeck.web import routes_works, services_hooks

    app, _presses = _spoken_app(
        tmp_path, monkeypatch, lambda **extra: replace(_idle(**extra), labels=("epic-branch",))
    )
    real = routes_works.load_work_detail

    async def detail(app_, ref, **kw):
        return replace(await real(app_, ref, **kw), deck_release=True)

    monkeypatch.setattr(routes_works, "load_work_detail", detail)
    monkeypatch.setattr(work_keeper, "owner_chat", lambda state, ref: "chat-1")
    monkeypatch.setattr(
        work_keeper, "current_leg", lambda state, chat: SimpleNamespace(key="epic-leg")
    )
    # The epic sits in a tracker and its code elsewhere, named as ``work_epic_layout`` names
    # them: keys lowercased, values as each project's manifest spells them.
    layout = epic_branch.Layout(
        code={"eerovil/agentdeck": ("Eerovil/Shop",)},
        trackers={"eerovil/shop": ("Eerovil/AgentDeck", "eerovil/AgentDeck")},
    )
    monkeypatch.setattr(work_start, "epic_layout", lambda app_: layout)

    async def not_opted_in(repository, number, *, strict=False):
        return False, ""

    monkeypatch.setattr(epic_branch, "_opted_in_issue", not_opted_in)
    pressed, registered, asked, failing = [], [], [], []
    refs = ["eerovil/agentdeck#20", "eerovil/agentdeck#21"]
    # A project that waits for a person: the press is then recorded as their Merge.
    answer = {"refs": refs, "text": "AgentDeck: Release pressed.", "approve": True}

    class Release:
        def handles(self, work_id):
            return True

        async def release_press(self, work_id, repositories, trackers=None):
            pressed.append((work_id, repositories))
            # The real owner check finds the tracker's epic whatever the spelling.
            epic = work_id.partition(":")[2]
            why = await epic_release_press.owner_problem(
                epic_release_press.ReleaseGitHub(), epic, 5, repositories, trackers
            )
            assert why == ""
            return dict(answer)

        async def request_merge(self, work_id, *, only=None):
            asked.append(only)
            if failing:
                raise failing[0]
            return "eerovil/agentdeck#20 has no review pass yet"

    app.state.work_release = Release()
    state = app.state.app_state

    def register(app_, key, refs_):
        registered.extend((key, ref) for ref in refs_)
        return True

    monkeypatch.setattr(services_hooks, "register_pulls", register)

    def say(words="Merge agentdeck 5"):
        _hear(state, words)
        return _say(_client(app)).json()

    said = say()
    assert (said["state"], said["button"]) == ("sent", "Release"), said
    assert "no review pass yet" in said["detail"]
    # "Release" and "julkaise" ask for it too (review r-25b7f64b06a8); each is one press.
    for words in ("Release agentdeck 5", "julkaise 5"):
        said = say(words)
        assert (said["state"], said["button"]) == ("sent", "Release"), (words, said)
    assert len(pressed) == 3
    del pressed[1:]
    registered[2:] = []
    del asked[1:]
    assert pressed == [(WORK.work_id, ["Eerovil/Shop"])]
    assert [(key, ref.number, ref.work_id) for key, ref in registered] == [
        ("epic-leg", 20, WORK.work_id),
        ("epic-leg", 21, WORK.work_id),
    ]
    assert asked == [refs], "the Merge is for exactly the release's"
    # A registration that failed or was not stored is uncertain, naming both open ones, with
    # no Merge recorded; pressing again registers both and records it (review r-6c2e51170ca2).
    registered.clear()

    def broken(*_args):
        raise OSError("disk full")

    for failure in (broken, lambda *_args: False):
        monkeypatch.setattr(services_hooks, "register_pulls", failure)
        said = say()
        assert said["state"] != "sent", said
        assert all(ref in said["detail"] for ref in refs) and "again is safe" in said["detail"]
        assert len(asked) == 1, "no Merge is recorded after a registration failed"
    monkeypatch.setattr(services_hooks, "register_pulls", register)
    said = say()
    assert said["state"] == "sent", said
    assert [ref.number for _key, ref in registered] == [20, 21] and asked[-1] == refs
    # What the deck registered before the press is not written again (#5269).
    monkeypatch.setattr(
        state, "pull_requests_for", lambda key, chats=None: tuple(ref for _k, ref in registered)
    )
    said = say()
    assert said["state"] == "sent" and len(registered) == 2 and asked[-1] == refs, said
    monkeypatch.setattr(state, "pull_requests_for", lambda key, chats=None: ())
    # GitHub opened one and the next could not be (a draft found): uncertain, the reason
    # named, nothing registered or noted, no Merge (review r-6921c7a2f5df).
    registered.clear()
    answer.update(
        refs=refs[:1],
        approve=False,
        unfinished="eerovil/agentdeck#21 is a draft; mark it ready for review, then press"
        f" Release again; already open: {refs[0]}",
    )
    asked.clear()
    said = say()
    assert said["state"] != "sent" and "is a draft" in said["detail"], said
    assert registered == [] and asked == []
    answer.pop("unfinished")
    answer.update(refs=refs, approve=True)
    said = say()
    assert said["state"] == "sent", said
    assert [ref.number for _key, ref in registered] == [20, 21] and asked == [refs]
    # The Merge refused after they are open and registered: uncertain, not "not sent".
    from agentdeck.work_release import PressRefused

    failing.append(PressRefused("eerovil/agentdeck#31 is open on the Work"))
    said = say()
    assert said["state"] != "sent" and "not sent" not in said["detail"].lower(), said
    assert all(ref in said["detail"] for ref in refs) and "#31" in said["detail"]
    # The Merge's call failing is uncertain, not done (review r-742aa65daeb0).
    failing[:] = [RuntimeError("services process went away")]
    said = say()
    assert said["state"] != "sent" and "pressing Release again is safe" in said["detail"], said
    # Once the Work no longer offers Release, "release" asks for nothing: no Merge is pressed.
    failing.clear()
    monkeypatch.setattr(routes_works, "load_work_detail", real)
    before = (len(pressed), len(asked))
    said = say("Release agentdeck 5")
    assert said["state"] == "refused" and "nothing was sent" in said["detail"].lower(), said
    assert (len(pressed), len(asked)) == before


# --- Approve spec (#5383) ------------------------------------------------------------------------

SPEC_BODY = "## Spec\n\n<!-- agentdeck-spec -->"
SPEC_URL = f"https://github.com/{ORG}/agentdeck/issues/5#issuecomment-30"


def _spec_rev(body=SPEC_BODY):
    from agentdeck import spec_approval

    return spec_approval.revision(30, body)


def _spec_wait(**extra):
    """A spec-only Work whose agent posted its spec, waiting for a person's approval."""
    derived = _derived("spec_wait", "approve the spec", summary_url=SPEC_URL, spec_rev=_spec_rev())
    return _work_of(derived=derived, **extra)


class _SpecGitHub:
    """``gh_cli.run`` reading the issue, the spec comment, the comments since and open pulls."""

    def __init__(self):
        self.issue = {"state": "open", "labels": [{"name": "agent"}, {"name": "spec-only"}]}
        self.comment = {
            "id": 30, "body": SPEC_BODY, "html_url": SPEC_URL,
            "created_at": "2026-12-13T06:51:00Z", "updated_at": "2026-12-13T06:51:00Z",
        }
        self.later: list = [{"id": 30}]
        self.pulls: list = []
        self.fail = False
        self.reads = 0

    async def __call__(self, argv, *, timeout, repo=None, owner=None):
        import json

        self.reads += 1
        if self.fail:
            raise TimeoutError("timed out")
        path = " ".join(argv)
        if "pr list" in path:
            answer = self.pulls
        elif "/comments?" in path:
            assert "since=2026-12-13T06:50:59Z" in path
            answer = [self.later, *getattr(self, "extra_pages", [])]
        elif "issues/comments/30" in path:
            answer = self.comment
        else:
            answer = self.issue
        return 0, json.dumps(answer).encode()


def _spec_app(tmp_path, monkeypatch):
    from agentdeck import work_router
    from agentdeck.db import Db
    from agentdeck.scheduled_messages import ScheduledMessageService

    app, gh, holder = _route_app(tmp_path, monkeypatch, _spec_wait)
    github = _SpecGitHub()
    github.writes = gh
    monkeypatch.setattr(gh_cli, "run", github)
    store = Db(tmp_path / "messages.db")
    app.state.scheduled_messages = ScheduledMessageService(store, None, lambda _chat: None)
    policy = SimpleNamespace(spec_only_label="spec-only")
    app.state.work_release = SimpleNamespace(
        ports=SimpleNamespace(policy=lambda repo: policy), handles=lambda work_id: False
    )
    monkeypatch.setattr(
        work_router, "owner_of_issue", lambda state, repo, n, *a: ("chat-w", ISSUE)
    )
    return app, github, holder, store


def _settle(store, message_id, state, reason):
    """A send ending as the dispatch loop would end it."""
    with store._conn:
        store._conn.execute(
            "UPDATE scheduled_messages SET state = ?, reason = ? WHERE id = ?",
            (state, reason, message_id),
        )


def _approvals(store):
    return store._query("SELECT id, chat_id, message, state FROM scheduled_messages")


def test_approve_spec_is_offered_on_a_spec_wait_and_carries_the_spec_it_shows():
    work = _spec_wait()
    attention = operator_attention(work, work_status(work))
    (approve, *_rest) = buttons(work, attention)

    assert (approve.action, approve.label, approve.confirmed) == (
        "approve_spec", "Approve spec", _spec_rev()
    )
    assert approve.confirm == CONFIRMS["approve_spec"] and "approve_spec" in WRITES
    step = plan("approve_spec", work, attention, confirmed=_spec_rev())
    assert (step.kind, step.issue, step.body) == ("approve_spec", ISSUE, _spec_rev())
    # Not on any other Work.
    other = _idle()
    assert "approve_spec" not in [b.action for b in buttons(other, operator_attention(
        other, work_status(other)))]


def test_a_press_sends_one_approval_and_a_repeat_sends_nothing_more(tmp_path, monkeypatch):
    app, github, _, store = _spec_app(tmp_path, monkeypatch)
    client = _client(app)

    first = _post(client, "approve_spec", "press-0001", confirmed=_spec_rev())
    replay = _post(client, "approve_spec", "press-0001", confirmed=_spec_rev())
    again = _post(client, "approve_spec", "press-0002", confirmed=_spec_rev())

    assert first.status_code == 200 and "Spec approved" in first.text
    assert replay.status_code == 200 and "Already sent" in replay.text
    assert again.status_code == 409 and "already approved" in again.text
    ((row_id, chat_id, text, state),) = _approvals(store)
    assert row_id.endswith(f"@{_spec_rev()}:1") and (chat_id, state) == ("chat-w", "scheduled")
    assert "pressed Approve spec" in text and "remove the `spec-only` label" in text
    assert "no `parked` label" in text
    assert row_id in text and "updated_at 2026-12-13T06:51:00Z" in text
    # The deck itself wrote nothing to GitHub: its agent removes the label and leaves the trace.
    assert github.writes.calls == []


def test_a_press_from_an_older_card_or_a_work_that_no_longer_waits_sends_nothing(
    tmp_path, monkeypatch
):
    app, github, holder, store = _spec_app(tmp_path, monkeypatch)
    client = _client(app)

    older = _post(client, "approve_spec", "press-0001", confirmed=_spec_rev("older spec"))
    holder["card"] = _idle()
    moved = _post(client, "approve_spec", "press-0002", confirmed=_spec_rev())

    assert older.status_code == 409 and "a newer spec was posted" in older.text
    assert moved.status_code == 409 and "no longer waits" in moved.text
    assert _approvals(store) == [] and github.reads == 0


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda g: g.later.append({"id": 31}), "commented on the issue after the spec"),
        (lambda g: g.comment.update(body=SPEC_BODY + "\nedited"), "edited"),
        (lambda g: g.issue.update(labels=[{"name": "agent"}]), "no longer carries"),
        (lambda g: g.issue.update(state="closed"), "closed"),
        (lambda g: g.issue["labels"].append({"name": "Parked"}), "is parked"),
        (lambda g: g.pulls.append({"number": 9, "title": "x", "body": "Refs #5"}),
         "pull request for it is open"),
        (lambda g: setattr(g, "fail", True), "could not check the spec on GitHub"),
    ],
    ids=[
        "comment-since", "edited", "label-off", "closed", "parked", "pull-open", "unread",
    ],
)
def test_github_read_live_at_the_press_refuses_a_spec_that_moved_on(
    tmp_path, monkeypatch, change, why
):
    """The card is drawn from cached webhooks: the press checks GitHub itself, failing closed."""
    app, github, _, store = _spec_app(tmp_path, monkeypatch)
    change(github)

    response = _post(_client(app), "approve_spec", confirmed=_spec_rev())

    assert response.status_code == 409 and why in response.text
    assert _approvals(store) == []


def test_an_approval_proven_unsent_may_be_pressed_again_as_a_new_attempt(tmp_path, monkeypatch):
    from agentdeck import spec_approval

    app, github, _, store = _spec_app(tmp_path, monkeypatch)
    client = _client(app)
    _post(client, "approve_spec", "press-0001", confirmed=_spec_rev())
    first = spec_approval.attempt_id(WORK.work_id, _spec_rev(), 1)
    from agentdeck.scheduled_messages import HOLD_EXPIRED_REASON

    _settle(store, first, "failed", HOLD_EXPIRED_REASON)  # it never left the store

    again = _post(client, "approve_spec", "press-0002", confirmed=_spec_rev())

    assert again.status_code == 200, again.text
    assert [row[0][-2:] for row in _approvals(store)] == [":1", ":2"]
    # One that may have reached the agent is never sent again.
    _settle(
        store,
        spec_approval.attempt_id(WORK.work_id, _spec_rev(), 2),
        "failed",
        "injection cancelled",  # the runtime had it when the turn was cancelled
    )
    unsure = _post(client, "approve_spec", "press-0003", confirmed=_spec_rev())
    assert unsure.status_code == 409 and "look at the chat" in unsure.text
    assert len(_approvals(store)) == 2


def test_the_agent_acts_on_an_approval_only_while_its_chat_still_runs_the_work(
    tmp_path, monkeypatch
):
    """The approval may wait behind a running turn; the agent asks the deck before acting."""
    from agentdeck import spec_approval, work_router
    from agentdeck.web import deps

    app, github, _, store = _spec_app(tmp_path, monkeypatch)
    monkeypatch.setattr(deps, "resolve_chat_key", lambda request, key: (key, None))
    monkeypatch.setattr(app.state.app_state, "chat_identity_key", lambda key: key, raising=False)
    from test_issue_latest_comment import repeat_row

    monkeypatch.setattr(work_router, "configured_own_logins", lambda: frozenset({"deck-bot"}))
    github.extra_pages = [[repeat_row()]]
    client = _client(app)
    _post(client, "approve_spec", "press-0001", confirmed=_spec_rev())
    sent = spec_approval.attempt_id(WORK.work_id, _spec_rev(), 1)
    url = f"/api/works/{ORG}/agentdeck/5/approve-spec/claim"

    def claim(message_id=sent, sender="chat-w"):
        return client.post(url, json={"id": message_id, "from": sender}).json()

    assert claim() == {"work_id": WORK.work_id, "go": True, "why": ""}
    from test_issue_latest_comment import malformed_repeat

    for second in (False, True):
        github.extra_pages = [[dict(repeat_row(), body=malformed_repeat(second))]]
        assert claim()["go"] is False
    github.extra_pages = [[repeat_row()]]
    github.extra_pages.append([{"id": 31, "created_at": github.comment["created_at"]}])
    assert claim()["go"] is False
    github.extra_pages.pop()
    github.comment["updated_at"] = "2026-12-13T06:51:01Z"
    assert claim()["go"] is False
    github.fail = True
    assert claim()["go"] is False
    assert claim(sender="chat-other")["go"] is False
    assert claim(message_id=sent.replace(":1", ":7"))["go"] is False
    monkeypatch.setattr(
        work_router, "owner_of_issue", lambda state, repo, n, *a: ("chat-other", ISSUE)
    )
    assert claim() == {
        "work_id": WORK.work_id,
        "go": False,
        "why": "this chat no longer runs the Work",
    }


def test_an_unreadable_store_refuses_and_a_failed_store_is_never_made_again(
    tmp_path, monkeypatch
):
    """Unread is never "not approved" (helper checks of #5386); an error while
    storing may have stored the row, so that press settles as uncertain."""
    import sqlite3

    from agentdeck.web import deps

    app, github, _, store = _spec_app(tmp_path, monkeypatch)
    monkeypatch.setattr(deps, "resolve_chat_key", lambda request, key: (key, None))
    monkeypatch.setattr(app.state.app_state, "chat_identity_key", lambda key: key, raising=False)
    client = _client(app)
    real_load = store.load_scheduled_message

    def locked(message_id, *, strict=False):
        assert strict
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "load_scheduled_message", locked)
    unread = _post(client, "approve_spec", "press-0001", confirmed=_spec_rev())
    assert unread.status_code == 409 and "could not read the approvals" in unread.text
    monkeypatch.setattr(store, "load_scheduled_message", real_load)

    tried = []

    def lost(message):
        tried.append(message.id)
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(app.state.scheduled_messages, "schedule", lost)
    unsure = _post(client, "approve_spec", "press-0002", confirmed=_spec_rev())
    assert "may have stored the approval" in unsure.text
    _post(client, "approve_spec", "press-0002", confirmed=_spec_rev())
    assert len(tried) == 1
    # The claim, unread, never says go.
    url = f"/api/works/{ORG}/agentdeck/5/approve-spec/claim"
    claim = {"id": f"approve-spec:{WORK.work_id}@{_spec_rev()}:1", "from": "chat-w"}
    monkeypatch.setattr(store, "load_scheduled_message", locked)
    assert client.post(url, json=claim).json()["go"] is False
    assert real_load is not None


@pytest.mark.parametrize(
    "change",
    [
        {"user": {"login": "person"}},
        {"user": {"login": "another[bot]"}},
        {"updated_at": None},
        {"updated_at": "2026-10-29T08:00:01Z"},
        "reply",
        "malformed",
        {"body": "Reported again:\n\n<!-- claude-bot -->"},
        {"id": None},
    ],
)
def test_unproven_repeat_refuses_approval(tmp_path, monkeypatch, change):
    from test_issue_latest_comment import repeat_row

    from agentdeck import work_router

    app, github, _, store = _spec_app(tmp_path, monkeypatch)
    monkeypatch.setattr(work_router, "configured_own_logins", lambda: frozenset({"deck-bot"}))
    if isinstance(change, str):
        from test_issue_latest_comment import malformed_repeat

        change = {"body": malformed_repeat(change == "malformed")}
    github.extra_pages = [[dict(repeat_row(31), **change)], [repeat_row()]]
    response = _post(_client(app), "approve_spec", confirmed=_spec_rev())
    assert response.status_code == 409 and _approvals(store) == []


async def test_two_presses_overlap_on_verified_repeats(tmp_path, monkeypatch):
    import asyncio

    from test_issue_latest_comment import repeat_row

    from agentdeck import work_router
    from agentdeck.web.routes_works import _approve_spec

    app, github, _, store = _spec_app(tmp_path, monkeypatch)
    monkeypatch.setattr(work_router, "configured_own_logins", lambda: frozenset({"deck-bot"}))
    github.extra_pages = [[repeat_row(), repeat_row(33)]]
    both = asyncio.Barrier(2)

    async def read(argv, **kwargs):
        if "pr list" in " ".join(argv):
            await both.wait()
        return await github(argv, **kwargs)

    monkeypatch.setattr(gh_cli, "run", read)
    work = _spec_wait()
    step = plan(
        "approve_spec", work, operator_attention(work, work_status(work)), confirmed=_spec_rev()
    )
    request = SimpleNamespace(app=app)
    async with asyncio.timeout(3):
        results = await asyncio.gather(*(_approve_spec(request, step, "", "gh") for _ in range(2)))
    assert sorted(result for result, _ in results) == ["done", "done"]
    assert len(_approvals(store)) == 1


def _final_row(**changes):
    return {
        "ref": "a/b#9",
        "generation": "g",
        "offer": "o",
        "decision": "",
        "open": [{"id": "1"}],
        "incomplete": False,
        **changes,
    }


@pytest.mark.parametrize(
    "rows,offered",
    [
        ([{}], {"final_approve", "final_ship", "final_decline"}),
        ([{"open": []}], {"final_approve", "final_decline"}),
        ([{"decision": "decline"}], {"final_approve", "final_ship"}),
        ([{"decision": "approve"}], set()),
        ([{"offer": ""}], set()),
        ([{}, {"ref": "a/b#10", "offer": "p"}], set()),
        ([{"open": []}, {"ref": "a/b#10"}], {"final_approve", "final_ship", "final_decline"}),
    ],
)
def test_the_final_choices_fit_the_offer_shown(rows, offered):
    """#5670: what the card draws is what the press accepts; no extra review is offered."""
    from fastapi.templating import Jinja2Templates

    from agentdeck.web import render

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    rows = [_final_row(**row) for row in rows]
    for row in rows:
        row.update(head="c" * 40, report="r", fixed=[], status="Ready")
        row["open"] = [
            dict(i, description="Focus moves", reason="Needs redesign", risk="Lost input")
            for i in row["open"]
        ]
    work = _work_of(derived=replace(_derived("waiting", "Ready"), final_reviews=tuple(rows)))
    template = templates.get_template("partials/work_final_review.html")
    html = template.render(card=work, review_place="work")
    attention = operator_attention(work, work_status(work))
    if any(row["open"] for row in rows):
        assert "1. Focus moves" in html and "Needs redesign" in html and "Lost input" in html
    last = rows[-1]
    confirmed = f"{last['ref']}|{last['generation']}|{last['offer']}"
    for action in ("final_approve", "final_ship", "final_decline", "final_grant", "allow_review"):
        assert (f'value="{action}"' in html) == (action in offered), action
        if action in offered:
            assert plan(action, work, attention, confirmed=confirmed).kind == action
        with pytest.raises(Refused):
            plan(action, work, attention, confirmed="a/b#9|g|old")
        if action not in offered:
            with pytest.raises(Refused):
                plan(action, work, attention, confirmed=confirmed)


@pytest.mark.asyncio
async def test_a_chat_page_shows_and_follows_its_works_final_review(tmp_path, monkeypatch):
    """#5683: the Work page's panel, on load and on the chat's stream, for the Work its address
    names: it appears, changes and goes, and no other Work of the shared chat shows there."""
    import asyncio
    import html as markup
    import re
    from urllib.parse import quote

    from test_work_ui import OTHER, _add, _app
    from test_work_ui import WORK as NAMED

    from agentdeck.web import routes_sse
    from agentdeck.web.routes_sse import _session_stream
    from agentdeck.web.work_view import WORKS_TOPIC

    app = _app(tmp_path)
    chat = _add(app, "claude_code:test:shared", NAMED, OTHER, title="Shared chat")
    service = app.state.work_overview
    await service.refresh()
    first = service.overview

    def show(**reviews):
        """Every named Work's card with one final report at that offer, and a publish."""
        cards = []
        for card in first.cards:
            name = "named" if card.work_id == NAMED.work_id else "other"
            if name in reviews:
                row = _final_row(
                    ref=f"a/{name}#9", offer=reviews[name], head="c" * 40, report="r",
                    fixed=[], status="Ready",
                    open=[dict(id="1", description="d", reason="r", risk="k")],
                )
                derived = replace(_derived("waiting", "Ready"), final_reviews=(row,))
                card = replace(card, derived=derived)
            cards.append(card)
        service.overview = replace(first, cards=tuple(cards))
        app.state.app_state.bus.publish(WORKS_TOPIC)

    path = f"/sessions/{chat}?work={quote(NAMED.work_id, safe='')}"
    client = _client(app)
    show(other="o")
    page = client.get(path).text
    assert 'sse-swap="final-review"' in page and "Accept and merge" not in page
    show(named="one", other="o")
    page = client.get(path).text
    slot = page.split('id="session-final-review"', 1)[1].split("</details>", 1)[0]
    assert "a/named#9" in slot and "a/other#9" not in page
    # Under an open question, next to the message box, so a tall one never hides it.
    places = ["pending-interaction-slot", "step-questions-slot", "session-final-review"]
    order = [page.index(f'id="{name}"') for name in places]
    assert order == sorted(order)
    assert f'hx-post="{work_href(NAMED.work_id)}/action"' in slot
    assert 'value="a/named#9|g|one"' in slot and "data-final-choose" in slot
    for action in ("final_approve", "final_ship", "final_decline"):
        assert f'value="{action}"' in slot
    stream_url = markup.unescape(re.search(r'sse-connect="(/events/sessions/[^"]+)"', page)[1])
    assert stream_url.endswith("&work=" + quote(NAMED.work_id))

    class Page:
        query_params: dict = {}
        headers: dict = {}

        async def is_disconnected(self):
            return False

    Page.app = app

    async def pushed(stream):
        async with asyncio.timeout(5):
            async for event in stream:
                if event.startswith("event: final-review\n"):
                    return event

    # The review ended between the page load and the connect: the first push clears the page.
    show(other="o")
    stream = _session_stream(Page(), chat, work=NAMED.work_id)
    assert await pushed(stream) == "event: final-review\ndata: \n\n"
    show(named="one", other="o")
    assert "a/named#9|g|one" in await pushed(stream)
    # What moved only the other Work sends nothing: the next push is this Work's change.
    show(named="one", other="o2")
    show(named="two", other="o2")
    changed = await pushed(stream)
    assert "a/named#9|g|two" in changed and "a/other" not in changed
    # A change read in the pass that moves the chat to another account still arrives.
    state, moves = app.state.app_state, []
    same = state.chat_identity_key(chat)

    async def moved(*_, **asked):
        moves.append(asked["to_key"])
        shown = routes_sse.resolve_session(SimpleNamespace(app=app), chat)
        return shown, SimpleNamespace(offset=0, seq=0, html=""), None, []

    with monkeypatch.context() as patch:
        patch.setattr(routes_sse, "_migrate_leg", moved)
        patch.setattr(state, "chat_identity_key", lambda _, same=same: same)
        patch.setattr(state, "chat_reachable_leg_key", lambda _: "claude_code:test:leg2")
        show(named="three")
        state.bus.publish(next(iter(routes_sse._CHAT_VIEW_TOPICS)))
        assert "a/named#9|g|three" in await pushed(stream)
        assert moves == ["claude_code:test:leg2"]
    show()
    assert await pushed(stream) == "event: final-review\ndata: \n\n"
    await stream.aclose()

    # A chat that left the Work shows none of it, nor the Work it is still in.
    show(named="one", other="o")
    service.overview = replace(
        service.overview,
        projection=SimpleNamespace(works_for_chat=lambda _: (OTHER,), works=()),
    )
    stream = _session_stream(Page(), chat, work=NAMED.work_id)
    assert await pushed(stream) == "event: final-review\ndata: \n\n"
    await stream.aclose()


@pytest.mark.asyncio
async def test_a_chat_shows_the_final_review_of_a_work_the_front_page_dropped(
    tmp_path, monkeypatch
):
    """#5683: idle for over a week, the Work is on no overview card; its chat still offers what
    its Work page does, on load and on the stream, and one with no final review builds nothing."""
    import asyncio
    import sqlite3
    import time
    from datetime import timedelta
    from urllib.parse import quote

    from test_work_ui import NOW, PullRequestRef, _add, _app, _board
    from test_work_ui import WORK as issue

    from agentdeck import final_review as fr
    from agentdeck.review_pool import Admission
    from agentdeck.state import chat_topic
    from agentdeck.web import routes_sse, routes_works, work_view
    from agentdeck.work_release import Pull

    app = _app(tmp_path, board=_board())
    monkeypatch.setattr(work_view, "_switched", lambda *_: True)
    monkeypatch.setattr(routes_sse, "WORK_PAGE_MIN_INTERVAL_S", 0.02)

    async def unread(*_):
        return False

    monkeypatch.setattr(work_view, "_reread_issue", unread)
    state, db, head = app.state.app_state, app.state.control_db, "b" * 40
    chat = _add(app, "claude_code:test:old", issue, last_activity=NOW - timedelta(days=9))
    state.set_pull_requests(chat, (PullRequestRef(issue.repository, 91),))
    row = {"state": "OPEN", "headRefOid": head, "baseRefName": "master", "isDraft": False}
    app.state.issues.cached_pulls = lambda wanted: {ref: row for ref in wanted}
    pull = issue.repository + "#91"
    pool = Admission(db.path, lambda _: [pull], lambda: state.bus.publish("reviews"))
    for old in ("a" * 40, head):
        for kind in ("asked", "findings", "changes"):
            data = {"request": old, "text": "Keep the draft when the page refreshes."}
            db.append_review_event(pull, old, kind, kind + old, time.time(), data)
    await app.state.work_overview.refresh()
    assert not app.state.work_overview.overview.cards

    builds, real = [], routes_works.load_work_detail

    async def counted(*args, **kwargs):
        builds.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(routes_works, "load_work_detail", counted)
    client = _client(app)
    path = f"/sessions/{chat}?work={quote(issue.work_id, safe='')}"
    assert 'class="final-review"' not in client.get(path).text and not builds

    class Page:
        query_params: dict = {}
        headers: dict = {}

        async def is_disconnected(self):
            return False

    Page.app = app
    stream = routes_sse._session_stream(Page(), chat, work=issue.work_id)

    async def pushed():
        async with asyncio.timeout(5):
            async for event in stream:
                if event.startswith("event: final-review\n"):
                    return event

    assert await pushed() == "event: final-review\ndata: \n\n" and not builds
    # Stored with nothing but the ``reviews`` topic to say so: the overview does not move.
    pr = Pull(pull, "OPEN", False, head)
    asked = fr.prepare(pool, issue.work_id, pr)
    state.bus.publish("reviews")
    shown = await pushed()
    assert 'class="final-review"' in shown and 'value="final_approve"' not in shown
    with pool.write() as c:
        fixed = [dict(id="3", description="Kept the draft on refresh.")]
        body = dict(
            generation=asked["generation"], action="report", head=head, fixed=fixed, open=[]
        )
        report = fr.submit(c, issue.work_id, pr, "diff", body)
        fr.save(c, pull, head, report | dict(checked=True, offer="o", status="Ready"))
    state.bus.publish("reviews")
    shown = await pushed()
    assert 'value="final_approve"' in shown
    for page in (client.get(path).text, client.get(work_href(issue.work_id)).text):
        assert 'value="final_approve"' in page

    # A read that fails leaves the chat's page as it is, and its load opens without the review.
    failed = asyncio.Event()

    async def broken(*_, **__):
        failed.set()
        raise RuntimeError("no answer")

    with monkeypatch.context() as patch:
        patch.setattr(routes_works, "load_work_detail", broken)
        state.bus.publish("reviews")
        page = client.get(path)
        slot = page.text.split('id="session-final-review"', 1)[1].split("</div>", 1)[0]
        assert page.status_code == 200 and slot.endswith("data-hold-in-use>")
        failed.clear()
        following = asyncio.create_task(pushed())
        await asyncio.wait_for(failed.wait(), 5)
        await asyncio.sleep(0.02)
        assert not following.done()
    # So does a failed look at whether a final review is stored.
    failed.clear()

    def unreadable(*_):
        failed.set()
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "_query_or_raise", unreadable)
        state.bus.publish("reviews")
        await asyncio.wait_for(failed.wait(), 5)
        await asyncio.sleep(0.02)
        assert not following.done()
    # The chat's own change alone is followed too: no other topic says this one.
    db._conn.execute("DELETE FROM review_events WHERE pull = ?", (pull,))
    db._conn.commit()
    state.bus.publish(chat_topic(chat))
    assert await following == "event: final-review\ndata: \n\n"
    await stream.aclose()


@pytest.mark.parametrize("incomplete", [False, True])
def test_a_final_review_on_the_card_is_the_only_place_for_ship_now(incomplete):
    """#5670: also one that waits for nothing because its review text was cut."""
    from agentdeck.work_actions import ship_now_refusal

    work = _work_of(derived=_derived("reviews_not_passed", "Reviews not passed"))
    assert not ship_now_refusal(work, True, ["a/b#9"])
    rows = (_final_row(incomplete=incomplete, offer=""),)
    work = _work_of(derived=replace(work.derived, final_reviews=rows))
    assert "final review decides" in ship_now_refusal(work, True, ["a/b#9"])


@pytest.mark.parametrize("kind", ["ready", "testing", "question"])
def test_merge_approves_the_final_offer_its_button_was_drawn_for(kind):
    """#5738: every finding fixed, so the ordinary Merge shows, and the panel has no choices."""
    from fastapi.templating import Jinja2Templates

    from agentdeck.web import render

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    row = _final_row(
        ref="a/b#9", generation="g", offer="o", decision="", head="c" * 40, report="r",
        fixed=[dict(id="1", description="Fixed focus")], open=[], complete=True,
    )
    derived = _derived(
        kind, "Ready", final_reviews=(row,), final_clear=True,
        **({"ready_pr": 9} if kind == "question" else {"pr": 9}),
    )
    work = _work_of(derived=derived)
    attention = operator_attention(work, work_status(work))
    shown = [*tried_buttons(work), *buttons(work, attention)]
    merge = next(b for b in shown if b.action == "merge")
    assert merge.confirmed == "a/b#9|g|o" and "no one has reviewed the fixes" in merge.confirm
    step = plan("merge", work, attention, deck_release=True, confirmed=merge.confirmed)
    assert (step.kind, step.body) == ("final_approve", merge.confirmed)
    for stale in ("", "a/b#9|g|older"):
        with pytest.raises(Refused):
            plan("merge", work, attention, deck_release=True, confirmed=stale)
    for kept in ((), (row,)):  # ready by a review since: not what that page asked
        ordinary = _work_of(derived=_derived("ready", "Ready", pr=9, final_reviews=kept))
        offered = operator_attention(ordinary, work_status(ordinary))
        with pytest.raises(Refused):
            plan("merge", ordinary, offered, deck_release=True, confirmed=merge.confirmed)
        assert plan("merge", ordinary, offered, deck_release=True).kind == "deck_merge"
    html = templates.get_template("partials/work_final_review.html").render(
        card=work, review_place="work"
    )
    assert "Fixed focus" in html and "no further review" in html
    assert "<form" not in html and "data-final-choose" not in html


@pytest.mark.parametrize("shared", [False, True])
def test_no_stop_offers_an_extra_review(shared):
    derived = _derived(
        "reviews_not_passed", "Reviews not passed", review_rev="a|rev", shared_review=shared
    )
    work = _work_of(derived=derived)
    attention = operator_attention(work, work_status(work))
    shown = buttons(work, attention)
    assert [b.action for b in shown] == ["open", "hide"]
    with pytest.raises(Refused):
        plan("allow_review", work, attention, confirmed="a|rev")


@pytest.mark.browser
@pytest.mark.asyncio
@pytest.mark.parametrize("final", [True, False, "joint"])
async def test_reviews_not_passed_on_phone(tmp_path, monkeypatch, final):
    import time

    from conftest import async_playwright
    from test_web import _live_server
    from test_work_ui import WORK as issue
    from test_work_ui import PullRequestRef, _add, _app, _board

    app = _app(tmp_path, board=_board())
    from agentdeck.web import work_view

    monkeypatch.setattr(work_view, "_switched", lambda *_: True)
    worker = _add(app, "claude_code:test:worker", issue, title="Worker chat")
    app.state.app_state.set_pull_requests(
        worker,
        tuple(
            PullRequestRef(issue.repository, n) for n in ((91, 92) if final == "joint" else (91,))
        ),
    )
    row = {"state": "OPEN", "headRefOid": "b" * 40, "baseRefName": "master", "isDraft": False}
    app.state.issues.cached_pulls = lambda wanted: {ref: row for ref in wanted}
    db = app.state.control_db
    pull = issue.repository + "#91"
    second = [issue.repository + "#92"] if final == "joint" else []
    if second:
        db.register_chat_pull_requests(
            worker,
            [worker],
            [PullRequestRef(issue.repository, n, issue.work_id) for n in (91, 92)],
        )
    if final:
        from agentdeck import final_review as fr
        from agentdeck.review_pool import Admission

        pool = Admission(
            db.path, lambda _: [pull, *second], lambda: app.state.app_state.bus.publish("reviews")
        )
    for head in ("a" * 40, "b" * 40):
        for kind in ("asked", "findings", "changes"):
            data = {"text": "Keep the draft when the page refreshes."} if kind == "findings" else {}
            if final:
                data["request"] = head
            for ref in (pull, *second):
                db.append_review_event(ref, head, kind, ref + kind + head, time.time(), data)
    await app.state.work_overview.refresh()
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")
    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.add_init_script(
            "document.addEventListener('htmx:sseOpen', () => { window.__sseOpen = true; }, true)"
        )
        await page.goto(base + "/")
        card = page.locator(f'[data-work-id="{issue.work_id}"]').first
        assert "Reviews not passed" in await card.inner_text(timeout=3000)
        if final:
            from unittest.mock import AsyncMock

            from agentdeck.work_release import Pull

            await page.wait_for_function("() => window.__sseOpen === true", timeout=5000)
            pr = Pull(pull, "OPEN", False, head)
            state = fr.prepare(pool, issue.work_id, pr)
            with pool.write() as c:
                report = fr.submit(
                    c,
                    issue.work_id,
                    pr,
                    "diff",
                    dict(
                        generation=state["generation"],
                        action="report",
                        head=head,
                        fixed=[dict(id="3", description="Kept the draft on refresh.")],
                        open=[
                            dict(
                                id="1",
                                description="Focus can move after a refresh.",
                                reason="Changing keyboard handling needs another review.",
                                risk="Typing could go into the wrong field.",
                            )
                        ],
                    ),
                )
                report["checked"] = True
                fr.save(c, pull, head, report)
            beside = {}
            for ref in second:
                other = fr.prepare(pool, issue.work_id, Pull(ref, "OPEN", False, head))
                with pool.write() as c:
                    empty = dict(
                        generation=other["generation"],
                        action="report",
                        head=head,
                        fixed=[],
                        open=[],
                    )
                    other = fr.submit(
                        c, issue.work_id, Pull(ref, "OPEN", False, head), "diff", empty
                    )
                    other["checked"] = True
                    fr.save(c, ref, head, other)
                beside[ref] = other

            def offered():
                """What the second pull request's report says now, after each publish."""
                with pool.write() as c:
                    return {ref: fr.read(c, issue.work_id, ref)[1] for ref in second}

            members = {
                pull: dict(
                    head=head,
                    base="",
                    state="OPEN",
                    generation=state["generation"],
                    report=report["report"],
                    proof="test",
                )
            }
            for ref, other in beside.items():
                members[ref] = dict(
                    members[pull], generation=other["generation"], report=other["report"]
                )
            states = {pull: report, **offered()}
            fr.publish(pool, issue.work_id, states, members, "Final tests failed")
            await app.state.work_overview.refresh()
            await card.get_by_text("Final tests failed", exact=False).first.wait_for(timeout=5000)
            assert not await card.locator(".final-review").count()
            # The chat a phone opens from the row (#5683), left open through every change below.
            phone = await browser.new_page(
                viewport={"width": 390, "height": 844}, service_workers="block"
            )
            monkeypatch.setattr(app.state.config.inject, "enabled", True)
            monkeypatch.setattr(app.state.injector, "can_queue", lambda _: True)
            await phone.goto(base + "/")
            await phone.locator(f'[data-work-id="{issue.work_id}"] .fr-body').first.click()
            in_chat = phone.locator("#session-final-review .final-review")
            line = in_chat.locator("summary")
            await line.filter(has_text="Final tests failed").wait_for(timeout=5000)
            assert "/works/" not in phone.url
            assert await in_chat.get_attribute("data-final-choose") is None
            await line.click()
            box = phone.locator('.inject-form textarea[name="message"]')
            await box.fill("half a thought")
            long_chat = """() => {
                const tall = document.createElement('div');
                tall.style.height = '2000px';
                document.querySelector('.transcript').prepend(tall);
            }"""
            await phone.evaluate(long_chat)
            place = await phone.evaluate(
                "() => { const pane = document.querySelector('.session-detail');"
                " pane.scrollTop = 400; return pane.scrollTop; }"
            )
            assert place == 400
            # Where the text stands on the screen: the browser moves scrollTop itself to hold
            # it still when something above it loads late.
            stands = "() => document.querySelector('.transcript > div').getBoundingClientRect().top"
            place = await phone.evaluate(stands)
            with pool.write() as c:
                report = fr.submit(
                    c,
                    issue.work_id,
                    pr,
                    "diff",
                    dict(
                        report,
                        action="report",
                        open=[dict(report["open"][0], risk="Typing could change the wrong field.")],
                    ),
                )
                report["checked"] = True
                fr.save(c, pull, head, report)
            members[pull]["report"] = report["report"]
            fr.publish(pool, issue.work_id, {pull: report, **offered()}, members, "")
            await app.state.work_overview.refresh()
            choice = "Merge tested changes? · 1 open"
            await card.locator(".fr-body").filter(has_text=choice).wait_for(timeout=5000)
            assert await card.get_attribute("data-front-section") == "needs_you"
            assert not await page.locator(".final-review").count()
            names = ["Accept and merge", "Ship now, fix later", "Keep held"]
            await line.filter(has_text="Merge tested").wait_for(timeout=5000)
            assert await in_chat.get_attribute("data-final-choose") is not None
            assert await in_chat.evaluate("e => e.open")
            assert await in_chat.locator("button").all_inner_texts() == names
            for button in await in_chat.locator("button").all():
                assert (await button.bounding_box())["height"] >= 44
            assert "Typing could change" in await in_chat.inner_text()
            assert await box.input_value() == "half a thought"
            assert await box.evaluate("e => e === document.activeElement")
            assert abs(place - await phone.evaluate(stands)) <= 1
            for part in ("#session-action-bar", "[data-session-final-review]"):
                await _no_overflow(phone, 390, part)
            if shots:
                await in_chat.scroll_into_view_if_needed()
                await phone.screenshot(path=f"{shots}/{'joint-' if second else ''}chat-open.png")
            await line.click()
            # On a fresh load the choice is in sight, unopened.
            await phone.goto(base + "/")
            await phone.locator(f'[data-work-id="{issue.work_id}"] .fr-body').first.click()
            await line.wait_for()
            assert phone.url.startswith(base + "/chats/")
            assert not await in_chat.evaluate("e => e.open")
            await phone.wait_for_timeout(300)
            seen = await in_chat.bounding_box()
            assert seen["height"] <= 48
            assert await in_chat.evaluate(
                "e => { const r = e.getBoundingClientRect();"
                " return e.contains(document.elementFromPoint(r.left + 20, r.top + 20)); }"
            )
            # A question that arrives for a reader further up brings it into sight too, with the
            # whole question above the message box.
            await phone.evaluate(long_chat)
            asked = await phone.evaluate(
                """async () => {
                     const pane = document.querySelector('.session-detail');
                     document.body.dispatchEvent(new Event('pointerdown', {bubbles: true}));
                     pane.scrollTop = 200;
                     for (let n = 5; n--;) await new Promise(requestAnimationFrame);
                     if (pane.scrollTop > 400) return 'did not stay up';
                     const slot = document.getElementById('pending-interaction-slot');
                     slot.innerHTML = '<section id="pending-interaction" style="height:300px">' +
                       '<form data-agentdeck-action="interaction"></form></section>';
                     slot.dispatchEvent(new Event('htmx:afterSwap', {bubbles: true}));
                     for (let last = -1, still = 0; still < 10; last = pane.scrollTop) {
                       await new Promise(requestAnimationFrame);
                       still = pane.scrollTop === last ? still + 1 : 0;
                     }
                     const place = e => document.querySelector(e).getBoundingClientRect();
                     const line = place('#session-final-review .final-review');
                     return [place('#pending-interaction').bottom <= line.top,
                             line.bottom <= place('.inject-form').top,
                             place('#pending-interaction').top >= pane.getBoundingClientRect().top];
                   }"""
            )
            assert asked == [True, True, True]
            # So it is under an open question taller than the screen.
            await phone.evaluate(
                "() => { document.getElementById('pending-interaction-slot').innerHTML ="
                " '<div style=\"height:1500px\"></div>';"
                " const pane = document.querySelector('.session-detail');"
                " pane.scrollTop = pane.scrollHeight; }"
            )
            assert await in_chat.evaluate(
                "e => { const r = e.getBoundingClientRect();"
                " return e.contains(document.elementFromPoint(r.left + 20, r.top + 20)); }"
            )
            if shots:
                await phone.screenshot(path=f"{shots}/{'joint-' if second else ''}chat.png")
            # Reconnect with the old markup and revision but no change to the review (#5699).
            height = (await card.bounding_box())["height"]
            await card.evaluate("""row => {
                row.dataset.workRev = row.dataset.workRev.replace(/:summary$/, '');
                row.insertAdjacentHTML('beforeend', '<details class="final-review">Old</details>');
                htmx.reconnectSSE(row.closest('[sse-connect]'), true);
            }""")
            await card.locator(".final-review").wait_for(state="detached", timeout=5000)
            assert (await card.bounding_box())["height"] <= height + 2
            await _no_overflow(page, 390)
            if shots:
                await card.screenshot(path=f"{shots}/{'joint-' if second else ''}decision.png")
            await page.goto(base + "/inbox")
            assert choice in await card.inner_text()
            assert not await page.locator(".final-review").count()
            await page.close()
            desktop = await browser.new_page(
                viewport={"width": 1280, "height": 900}, service_workers="block"
            )
            await desktop.goto(base + "/")
            desktop_row = desktop.locator(f'[data-work-id="{issue.work_id}"]').first
            assert choice in await desktop_row.inner_text()
            assert not await desktop.locator(".final-review").count()
            if shots:
                await desktop_row.screenshot(path=f"{shots}/desktop.png")
            await desktop_row.locator(".fr-body").click()
            await desktop.wait_for_url(base + work_href(issue.work_id), timeout=3000)
            panel = desktop.locator("#work-status .final-review")
            await panel.locator("summary").click(timeout=3000)
            assert "Typing could change" in await panel.inner_text()
            assert await panel.locator("button").all_inner_texts() == names
            if shots:
                await panel.screenshot(path=f"{shots}/desktop-work.png")
            await desktop.close()
            page = await browser.new_page(
                viewport={"width": 390, "height": 844}, service_workers="block"
            )
            await page.goto(base + work_href(issue.work_id))
            panel = page.locator("#work-status .final-review")
            await panel.locator("summary").click(timeout=3000)
            await _no_overflow(page, 390)
            if shots:
                await panel.screenshot(path=f"{shots}/{'joint-' if second else ''}findings.png")
            action = AsyncMock(return_value={"ok": True})
            monkeypatch.setattr(app.state.work_release, "final_action", action, raising=False)
            approve = panel.locator("form:has([value=final_approve])")
            await approve.locator("[name=confirmed]").evaluate("e => e.value += 'stale'")
            await approve.locator("button").click()
            await (
                page.locator(".work-action-result")
                .filter(has_text="review changed")
                .first.wait_for(timeout=4000)
            )
            assert not action.await_count
            async with page.expect_response(
                lambda r: r.url.endswith("/action"), timeout=4000
            ) as response:
                await panel.get_by_role("button", name="Keep held").click()
            receipt = await response.value
            assert receipt.status == 200
            assert action.await_args.args[2]["action"] == "decline"
            posted = receipt.request.post_data
            replay = await page.request.post(
                receipt.url,
                data=posted,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": base,
                },
            )
            assert replay.ok and action.await_count == 1
            assert page.url.endswith(work_href(issue.work_id))
            # A hold redraws the open page once the pressed button loses focus, and leaves the
            # two merge choices.
            await page.evaluate("() => document.activeElement.blur()")

            def stored():
                with pool.write() as c:
                    return fr.read(c, issue.work_id, pull)[1]

            # A reader at the end of a long chat sees the line as it appears there.
            await phone.evaluate(long_chat)
            await phone.evaluate(
                "() => { const pane = document.querySelector('.session-detail');"
                " document.getElementById('session-final-review').innerHTML = '';"
                " pane.scrollTop = pane.scrollHeight; }"
            )
            # With no review and no answer to show, its place takes no room.
            assert not await phone.locator("[data-session-final-review]").is_visible()
            await phone.wait_for_timeout(100)
            old = stored()
            assert fr.decide(pool, issue.work_id, pull, old["generation"], old["offer"], "decline")
            held = stored()
            fr.publish(pool, issue.work_id, {pull: held, **offered()}, members, "")
            await app.state.work_overview.refresh()
            await panel.locator("summary").filter(has_text="Held by owner").wait_for(timeout=5000)
            if not await panel.evaluate("e => e.open"):
                await panel.locator("summary").click()
            assert await panel.locator("button").all_inner_texts() == names[:2]
            await _no_overflow(page, 390)
            await line.filter(has_text="Held by owner").wait_for(timeout=5000)
            assert await in_chat.get_attribute("data-final-choose") is None
            await phone.wait_for_function(
                "() => { const pane = document.querySelector('.session-detail');"
                " return pane.scrollHeight - pane.clientHeight - pane.scrollTop <= 2; }",
                timeout=2000,
            )
            await line.click()
            assert await in_chat.locator("button").all_inner_texts() == names[:2]
            # A press answers under the chat's own panel; a stale one is refused there.
            await in_chat.locator("form:has([value=final_approve]) [name=confirmed]").evaluate(
                "e => e.value += 'stale'"
            )
            await in_chat.get_by_role("button", name="Accept and merge").click()
            await (
                phone.locator("[data-session-final-review] > .work-action-result")
                .filter(has_text="review changed")
                .wait_for(timeout=4000)
            )
            assert action.await_count == 1
            if shots:
                await panel.screenshot(path=f"{shots}/held.png")
            # With a question box open in the chat, only the detail pages show choices. All three
            # pages show the question, and the release gets a press made from the chat.
            from agentdeck.models import Capability, InteractionQuestion, PendingInteraction
            from agentdeck.providers import PROVIDERS

            asking = PendingInteraction(
                "ask", "question", "t", None, "Timing",
                questions=(InteractionQuestion("q1", "Timing", "Which day suits you?"),),
            )
            provider = PROVIDERS["claude_code"]
            monkeypatch.setattr(
                provider, "pending_interaction",
                lambda _, session: asking if session.key == worker else None,
            )
            state = app.state.app_state
            chat = state.sessions[worker]
            state.update_session(
                replace(chat, capabilities=chat.capabilities | {Capability.INTERACT})
            )
            await app.state.work_overview.refresh()
            for shown, path, where in (
                (page, "/", f'[data-work-id="{issue.work_id}"]'),
                (page, work_href(issue.work_id), "#work-status"),
                (phone, phone.url, "#session-final-review"),
            ):
                await shown.goto(path if path.startswith("http") else base + path)
                panel = shown.locator(where).first.locator(".final-review")
                if path == "/":
                    assert not await panel.count()
                else:
                    await panel.locator("summary").filter(has_text="Held by owner").wait_for()
                    if not await panel.evaluate("e => e.open"):
                        await panel.locator("summary").click()
                    assert await panel.locator("button").all_inner_texts() == names[:2]
                asked = phone.locator("#pending-interaction") if shown is phone else page
                await asked.get_by_text("Which day suits you?").first.wait_for(timeout=3000)
                await _no_overflow(
                    shown, 390, *(["[data-session-final-review]"] if shown is phone else [])
                )
                if shots:
                    name = {"/": "front"}.get(path, "chat" if shown is phone else "work")
                    await shown.screenshot(path=f"{shots}/question-{name}.png")
            assert await phone.locator("#pending-interaction form input[type=text]").count()
            async with phone.expect_response(lambda r: r.url.endswith("/action")) as pressed:
                await panel.get_by_role("button", name="Accept and merge").click()
            assert (await pressed.value).status == 200
            assert action.await_args.args[2]["action"] == "approve"
            await browser.close()
            return
        if shots:
            await page.screenshot(path=f"{shots}/list.png")
        monkeypatch.setattr(app.state.work_release, "handles", lambda _: True, raising=False)
        await page.goto(base + work_href(issue.work_id))
        assert "Reviews not passed" in await page.inner_text("body")
        assert await page.locator("[data-work-ship-now]").count()
        assert not await page.get_by_text("Allow one more review").count()
        await _no_overflow(page, 390)
        if shots:
            await page.screenshot(path=f"{shots}/work.png")
        await browser.close()
