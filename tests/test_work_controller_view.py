"""A Work the Work Controller runs shows its last decision on every screen (#5826).

One table walks the statuses the Controller reaches and checks that the four places agree:
the front page's row (the messenger page lists the same rows), Needs you with its controls,
the Work page and the agent's Work read. Then the presses: Merge sends the Ready the page
showed, and "It works" records the live check and wakes the Controller with no close.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_work_actions import _client, _post, _route_app
from test_work_attention import PR, WORK, _ask, _row

from agentdeck.web.routes_works import _controller_json
from agentdeck.web.work_view import WorkDetail, _linked_output, _with_controller
from agentdeck.work_actions import MERGE, RETIRED_ACTIONS, TRIED_OK, buttons, tried_buttons
from agentdeck.work_attention import (
    NEEDS_ANSWER,
    READY_FOR_MERGE,
    RELEASE_BLOCKED,
    TRY_LIVE,
    UNSTARTED,
    operator_attention,
)
from agentdeck.work_controller import view as cv
from agentdeck.work_facts import Registration, work_facts
from agentdeck.work_overview import build_work_card
from agentdeck.work_story import (
    ACTIVE,
    AGENT_IDLE,
    FINISHED,
    IDLE,
    IN_PROGRESS,
    NEEDS_YOU,
    first_sentence,
    front_row,
    front_sections,
    work_status,
)

LINK = f"{WORK.repository}#7"
_NOW = datetime(2026, 12, 19, tzinfo=UTC)


def _view(status, *blockers, ready=None, pulls=((LINK, "open"),), known=True, why=""):
    if not known:
        return cv.unknown(why)
    return cv.ControllerView(
        known=True,
        status=status,
        blockers=tuple(cv.Blocker(*b) for b in blockers),
        pulls=tuple(cv.Pull(ref, state) for ref, state in pulls),
        ready_seq=ready,
    )


ONE_PULL = (Registration(PR, True),)


def _card(view, *, rows=None, registered=ONE_PULL, start_label="", attention=()):
    rows = {PR.lower(): _row()} if rows is None else rows
    facts = work_facts(WORK, rows=rows, registered=registered)
    facts = _with_controller(facts, view)
    card = build_work_card(WORK, issue=None, title="Work", facts=facts, attention=attention)
    return replace(card, start_label=start_label) if start_label else card


PRESS = ("needs Merge press", WORK.work_id, "owner", "press Merge on the Work page")
TRY = ("try it live", WORK.work_id, "owner", "open the app and send a message")
CLOSED = ("issue closed", WORK.work_id, "owner", "reopen the issue")
TESTS = ("tests running", LINK, "deck", "wait for the test run")
FAILED = ("test failed", LINK, "agent", "fix the failing test")

# (id, view, front section, Needs you category, buttons as (action, confirmed)). The page
# offers no Open: it would only open the page itself (#5899).
UNREAD = ("pull request unreadable", LINK, "deck", "read again")
CASES = [
    ("unreadable", _view("blocked", UNREAD, pulls=((LINK, ""),)), IN_PROGRESS, None, ()),
    ("starting", _view("starting"), IN_PROGRESS, None, ()),
    (
        "working",
        _view("working", ("needs Ready", WORK.work_id, "agent", "report Ready")),
        IN_PROGRESS,
        None,
        (),
    ),
    (
        "in-review",
        _view("in review", ("review pending", LINK, "deck", "wait")),
        IN_PROGRESS,
        None,
        (),
    ),
    (
        "updating",
        _view("updating", ("updating branch", LINK, "deck", "wait")),
        IN_PROGRESS,
        None,
        (),
    ),
    (
        "early-merge",
        replace(
            _view("in review", ("review pending", LINK, "deck", "wait"), ready=3), early_merge=True
        ),
        IN_PROGRESS,
        None,
        ((MERGE, "3"),),
    ),
    (
        "merge-press",
        _view("blocked", PRESS, ready=3),
        NEEDS_YOU,
        READY_FOR_MERGE,
        ((MERGE, "3"),),
    ),
    (
        "try-live",
        _view("checking live", TRY, ready=3),
        NEEDS_YOU,
        TRY_LIVE,
        ((TRIED_OK, ""),),
    ),
    ("owner-blocked", _view("blocked", CLOSED), NEEDS_YOU, RELEASE_BLOCKED, ()),
    # Several parties at once: the owner's blocker puts it in Needs you; Merge only for the
    # press blocker, and the others stay listed with who acts.
    (
        "mixed-party",
        _view("blocked", TESTS, FAILED, CLOSED, ready=2),
        NEEDS_YOU,
        RELEASE_BLOCKED,
        (),
    ),
    ("completed", _view("completed"), FINISHED, None, ()),
    # Completed, but closing the issue was refused: shown, and nothing waits on the owner.
    (
        "completed-close-refused",
        _view("completed", ("close refused", WORK.work_id, "owner", "close the issue by hand")),
        FINISHED,
        None,
        (),
    ),
    # No decision since the services process started: unknown, never stopped or finished.
    ("cold-memo", _view("", known=False, why=cv.COLD), IN_PROGRESS, None, ()),
]


@pytest.mark.parametrize(
    ("view", "section", "category", "shown"), [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_every_screen_shows_the_controllers_status(view, section, category, shown):
    from fastapi.templating import Jinja2Templates

    from agentdeck.web import render

    card = _card(view)
    status = work_status(card)
    row = front_row(card, current=True)
    attention = operator_attention(card, status)
    found = buttons(card, attention, page=True) + tried_buttons(card, page=True)

    # The front row and Needs you.
    assert row.section == section
    assert (attention.category if attention else None) == category
    assert tuple((b.action, b.confirmed) for b in found) == shown
    # Merge and It works are retired presses unless the Controller answers them (#5826).
    assert not {b.action for b in found if b.action not in (MERGE, "tried_ok")} & RETIRED_ACTIONS
    if not view.known:
        headline = "Unknown"
    elif any(b.cause == UNREAD[0] for b in view.blockers):
        headline = "Deck can’t read a pull request"
    elif status.kind == AGENT_IDLE:
        headline = "Waiting for the agent"
    elif view.try_offered:
        headline = "Try it live"
    else:
        headline = view.status.capitalize()
    assert status.headline == headline
    if not view.known:
        assert cv.COLD in status.summary
    owner = view.owner_blockers
    if owner and view.status != "completed":
        assert row.reason.startswith(owner[0].cause) or owner[0].cause in status.summary

    # The Work page: its status, every blocker with who acts, and the linked pull requests.
    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)

    # The front-page row (both layouts draw it) offers the same Merge or It works.
    front = templates.get_template("partials/work_front.html").make_module(
        {"work_overview": SimpleNamespace(front=SimpleNamespace(one_repository=True))}
    )
    drawn = str(front.row(row))
    row_controls = [(a, c) for a, c in shown if a in (MERGE, TRIED_OK)]
    assert [(b.action, b.confirmed) for b in row.controlled] == row_controls
    for action, confirmed in row_controls:
        assert f'data-front-action="{action}"' in drawn
        if confirmed:
            assert f'name="confirmed" value="{confirmed}"' in drawn
    if not row_controls:
        assert 'data-front-action="merge"' not in drawn
    detail = WorkDetail(card, None, ())
    html = templates.get_template("partials/work_detail.html").render(
        section="status", detail=detail, status=status
    )
    if view.early_merge:
        assert "Merge when ready" in drawn and "Merge when ready" in html
        assert 'name="confirmed" value="3"' in html
    assert f'data-work-controller="{view.status if view.known else "unknown"}"' in html
    # Every blocker with who acts, but the one the status box says (#5899, #5948).
    lead = view.lead
    if lead is not None:
        assert lead.cause in status.summary or lead.next_step in status.summary
    for blocker in view.blockers:
        listed = f'data-blocker-cause="{blocker.cause}" data-blocker-party="{blocker.party}"'
        assert (listed in html) == (blocker != lead)
    # The raw Controller status is the headline's; Next is not the summary again (#5948).
    assert "Work Controller: " not in html
    if lead is not None and lead.party != "owner":
        assert "data-wk-next" not in html
    # Its pull requests once: the Result lists them, so the status box does not (#5948).
    assert {o.url for o in card.outputs} >= {pull.url for pull in view.pulls}
    for pull in view.pulls:
        assert f'data-controller-pull="{pull.ref}"' not in html
    for action in ("approve_merge", "ship_now", "release", "start"):
        assert f'value="{action}"' not in html
    # Open chat leads to the chat the Controller started the Work in (#5886); none before.
    assert "data-wd-open-chat" not in html
    started = WorkDetail(replace(card, main_chat=("claude_code:a:s1", "/chats/c1")), None, ())
    opened = templates.get_template("partials/work_detail.html").render(
        section="status", detail=started, status=status
    )
    assert '<a class="wd-open-chat" href="/chats/c1" data-session-key="claude_code:a:s1"' in opened

    # The agent's Work read says the same.
    said = asyncio.run(_controller_json(SimpleNamespace(app=None), WORK, card))
    assert said["known"] == view.known and said["status"] == view.status
    assert said["ready_seq"] == view.ready_seq
    assert [(b["cause"], b["party"], b["next_step"]) for b in said["blockers"]] == [
        (b.cause, b.party, b.next_step) for b in view.blockers
    ]
    assert [p["ref"] for p in said["pull_requests"]] == [p.ref for p in view.pulls]


def test_an_agents_move_is_working_only_while_a_chat_runs():
    """#5877: the agent's move with no chat running a turn is idle and under Waiting, not
    Working now; with a chat running it is Working; the deck's or the owner's look as before."""

    def shown(view, working):
        card = replace(_card(view), working_count=working)
        status = work_status(card)
        sections = front_sections([front_row(card, current=True)])
        return status, sections

    agent = _view("working", FAILED)
    status, sections = shown(agent, 0)
    assert (status.tone, status.kind, status.headline) == (
        IDLE,
        AGENT_IDLE,
        "Waiting for the agent",
    )
    assert status.next == "agent: fix the failing test"
    assert status.summary.startswith("test failed")
    assert sections.active == () and len(sections.waiting) == 1
    assert sections.waiting[0].reason == "Next: agent: fix the failing test"

    status, sections = shown(agent, 1)
    assert (status.tone, status.headline) == (ACTIVE, "Working")
    assert len(sections.active) == 1 and sections.waiting == ()

    from agentdeck.work_chats import WAIT, state_of

    for working in (0, 1):
        status, sections = shown(_view("blocked", UNREAD, pulls=((LINK, ""),)), working)
        assert not sections.active and state_of(sections.waiting[0]) == WAIT
        assert sections.waiting[0].line == "Will retry on the next scan"
        assert status.headline == "Deck can’t read a pull request"
        assert shown(_view("blocked", UNREAD, CLOSED), working)[1].needs_you

    deck = _view("in review", TESTS)
    status, sections = shown(deck, 0)
    assert (status.tone, status.headline) == (ACTIVE, "In review")
    assert len(sections.active) == 1 and sections.waiting == ()

    for working in (0, 1):
        status, sections = shown(_view("blocked", FAILED, CLOSED), working)
        assert status.kind != AGENT_IDLE and status.headline == "Blocked"
        assert len(sections.needs_you) == 1


@pytest.mark.parametrize("why", [cv.COLD, cv.UNREACHABLE, cv.NOT_RUN])
def test_an_unknown_status_is_working_only_while_a_chat_runs(why):
    """#5883: no decision to show is never Working by itself. With no chat running a turn
    the Work waits, on the chat list too; with one running it is Working."""
    from agentdeck import work_chats

    unknown = _view("", known=False, why=why)
    for working, tone, state in ((0, IDLE, work_chats.WAIT), (1, ACTIVE, work_chats.RUN)):
        card = replace(_card(unknown), working_count=working)
        status = work_status(card)
        row = front_row(card, current=True)
        sections = front_sections([row])
        assert (status.headline, status.tone) == ("Unknown", tone)
        assert why in status.summary
        assert work_chats.state_of(row) == state
        assert (len(sections.active), len(sections.waiting)) == (working, 1 - working)


def test_a_closed_issue_the_controller_never_ran_reads_as_before_it():
    """#5883: the Controller's scan decides only open labelled issues and the Works it ran,
    so a closed one it never ran reads as it did before the Controller: Finish it. One it ran,
    and an open one, stay unknown until a scan decides them."""
    closed = replace(work_facts(WORK, rows={}, registered=()), finished_at=_NOW)
    assert _with_controller(closed, cv.unknown(cv.NOT_RUN)).controller is None
    for why in (cv.COLD, cv.UNREACHABLE):
        assert _with_controller(closed, cv.unknown(why)).controller == cv.unknown(why)
    still_open = work_facts(WORK, rows={}, registered=())
    assert _with_controller(still_open, cv.unknown(cv.NOT_RUN)).controller.not_run
    assert cv.parse({"work_id": WORK.work_id, "not_run": True}) == cv.unknown(cv.NOT_RUN)


def test_a_chats_question_keeps_its_path_and_the_owners_press_stays():
    card = _card(_view("blocked", PRESS, ready=3), attention=(_ask(),))
    row = front_row(card, current=True)
    assert row.section == NEEDS_YOU and row.attention.category == NEEDS_ANSWER
    assert [(b.action, b.confirmed) for b in buttons(card, row.attention)][:2] == [
        (MERGE, "3"),
        ("answer", ""),
    ]
    assert [b.action for b in row.controlled] == [MERGE]
    # With the Controller's status unknown (a restart, a failed read), the question stays in
    # Needs you, and no control that needs the Controller's decision is offered.
    for view in (_view("", known=False, why=cv.UNREACHABLE), _view("", known=False, why=cv.COLD)):
        cold = _card(view, attention=(_ask(),))
        row = front_row(cold, current=True)
        assert row.section == NEEDS_YOU and row.attention.category == NEEDS_ANSWER
        assert MERGE not in {b.action for b in buttons(cold, row.attention)}
        assert row.controlled == ()
    # The blocker's words never show the Work's own id.
    assert "github_issue:" not in work_status(_card(_view("blocked", PRESS, ready=3))).summary


# The agent's live-check note as #5891 left it: a plain ask, then technical evidence (#5899).
NOTE = (
    "Open the deck on your phone and tap New Work. "
    "healthz reads revision 5c8dab8f; GET /works/new answers 303 with X-AgentDeck-Open-Chat "
    "wc-new:5c8dab8f and the chat opens."
)


def _page(card):
    from fastapi.templating import Jinja2Templates

    from agentdeck.web import render

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    detail = WorkDetail(card, operator_attention(card, work_status(card)), ())
    return templates.get_template("partials/work_detail.html").render(
        section="status", detail=detail, status=work_status(card)
    )


@pytest.mark.parametrize("reply", ["I approve the spec.", "Please revise the proposal."])
def test_spec_approval_question_takes_priority_over_opening_a_pull(tmp_path, monkeypatch, reply):
    from test_work_story import _app, _insight, _interaction

    from agentdeck.config import WorkControllerRepository
    from agentdeck.models import TranscriptEvent
    from agentdeck.web.work_view import _attention
    from agentdeck.work_controller.controller import agent_brief

    repo = WorkControllerRepository(repository=WORK.repository)
    question = "Do you approve this spec for implementation?"
    for issue in (WORK.work_id, ""):
        brief = agent_brief(issue, repo, branch="agent/example")
        assert "Only after publication" in brief and "Only explicit approval" in brief
        assert question in brief
        # #6042: the spec opens with a part the owner can decide from.
        assert 'fold the rest under "Details for the agent"' in brief
        assert "$AGENTDECK_URL/api/guide/plan-check" in brief
        assert "Put the short part in the question." in brief
    from agentdeck.work_controller.policy import NO_PULL_STEP

    missing = ("no pull request", WORK.work_id, "agent", NO_PULL_STEP)
    card = _card(_view("blocked", missing, pulls=()), rows={}, registered=())
    assert front_row(card, current=True).section != NEEDS_YOU
    assert NO_PULL_STEP in _page(card)
    app = _app(tmp_path)
    state = app.state.app_state
    session = state.sessions["claude_code:test:worker"]

    def current():
        return replace(card, attention=_attention(app, _insight().insights, None, {}))

    session.last_role, session.last_text, session.last_event_seq = "agent", question, 1
    state.reconcile_open_question(session, (TranscriptEvent(1, "assistant", question),))
    with monkeypatch.context() as patch:
        _interaction(patch, "question", question)
        form = current()
        assert form.attention[0].interaction == "question"
    for waiting in (form, current()):
        row = front_row(waiting, current=True)
        assert row.section == NEEDS_YOU and row.attention.category == NEEDS_ANSWER
        status = _page(waiting) if waiting is form else work_status(waiting).summary
        assert question in status and missing[-1] not in status
        assert work_status(waiting).next == "your answer"

    session.last_role, session.last_text, session.last_event_seq = "user", reply, 2
    state.reconcile_open_question(session, (TranscriptEvent(2, "user", reply),))
    assert question not in work_status(current()).summary
    assert work_status(current()).kind == AGENT_IDLE


def test_a_live_try_shows_the_agents_note_once_under_a_plain_headline():
    try_live = ("try it live", WORK.work_id, "owner", NOTE)
    card = _card(_view("blocked", try_live, ready=36))
    status = work_status(card)
    html = _page(card)

    # Its turn, not an error; the note once, its first sentence with the rest folded.
    assert status.headline == "Try it live" and "Blocked" not in html
    assert status.summary == "Open the deck on your phone and tap New Work."
    assert html.count("tap New Work") == 1 and html.count("X-AgentDeck-Open-Chat") == 1
    assert "<details class=\"wd-status-summary wd-summary-fold\"" in html
    assert "<details class=\"wd-status-summary wd-summary-fold\" open" not in html
    # No raw Controller line, no repeat of the blocker, and no Open that opens this page.
    assert "Work Controller:" not in html and "Ready 36" not in html
    assert 'data-blocker-cause="try it live"' not in html
    assert 'value="open"' not in html and ">Open<" not in html
    assert 'value="tried_ok"' in html
    # The front page's row keeps the whole reason, as before.
    assert front_row(card, current=True).reason.startswith("try it live: Open the deck")

    # A blocker the status box does not show stays listed with who acts.
    mixed = _page(_card(_view("blocked", try_live, FAILED, ready=36)))
    assert 'data-blocker-cause="test failed" data-blocker-party="agent"' in mixed
    assert mixed.count("tap New Work") == 1
    # A short note has nothing to fold; one with no full stop gets one.
    short = ("try it live", WORK.work_id, "owner", "open the app and send a message")
    plain = work_status(_card(_view("checking live", short)))
    assert (plain.summary, plain.summary_more) == ("open the app and send a message.", "")
    told = first_sentence("Tap it, e.g. on v1.2. Then wait.")
    assert told == ("Tap it, e.g. on v1.2.", "Then wait.")
    long = "word " * 60
    head, rest = first_sentence(long)
    assert head.endswith("…") and len(head) <= 161 and rest.startswith("word")


def test_a_date_the_owner_set_holds_the_controllers_ask_until_then():
    from datetime import UTC, datetime, timedelta

    from agentdeck.work_date import WorkDate

    until = datetime.now(UTC) + timedelta(days=2)
    card = replace(
        _card(_view("blocked", PRESS, ready=3)),
        date=WorkDate(WORK.work_id, until.isoformat(), until),
    )
    assert front_row(card, current=True).section == IN_PROGRESS


def test_an_unstarted_controller_work_offers_start():
    card = _card(_view("waiting to start"), start_label="agent")
    attention = operator_attention(card, work_status(card))
    assert attention.category == UNSTARTED
    assert [b.action for b in buttons(card, attention)] == ["start", "open", "close"]


def test_its_pull_requests_are_the_controllers_links():
    """A link GitHub has not been read for yet is listed as not read; a cached pull request
    the Controller does not link leaves the card."""
    other = PR.replace("/7", "/8")
    rows = {PR.lower(): _row(), other.lower(): _row()}
    registered = (Registration(PR, True), Registration(other, True))
    view = _view("working", pulls=((LINK, "open"), (f"{WORK.repository}#9", "")))
    card = _card(view, rows=rows, registered=registered)
    # Only the Controller links #9: it joins the Result list and the API's list too.
    assert [o.number for o in card.outputs] == [7, 9]
    # The cache still adds its details to a link it has; the link alone has none.
    assert card.outputs[0].additions is not None and card.outputs[1].additions is None
    assert card.outputs[1].url == f"https://github.com/{WORK.repository}/pull/9"
    # The Controller's own facts win over the cache; a merge answer for another head goes,
    # one for the same head stays.
    cached = replace(card.outputs[0], merge_state="CLEAN", mergeable="MERGEABLE")
    merged = _linked_output(cv.Pull(LINK, "MERGED", False, "f" * 40, "main"), cached)
    assert (merged.state, merged.head, merged.base) == ("merged", "f" * 40, "main")
    assert merged.merge_state == "" and merged.mergeable == ""
    assert merged.additions is None and merged.files is None and not merged.file_list
    same = _linked_output(cv.Pull(LINK, "OPEN", True, cached.head, "master"), cached)
    assert (same.state, same.draft, same.merge_state) == ("open", True, "CLEAN")
    assert same.additions == cached.additions
    # Same head, but retargeted, or settled: the merge answer goes, the size stays.
    for pull in (
        cv.Pull(LINK, "OPEN", False, cached.head, "release"),
        cv.Pull(LINK, "MERGED", False, cached.head, "master"),
        cv.Pull(LINK, "CLOSED", False, cached.head, "master"),
    ):
        kept = _linked_output(pull, cached)
        assert (kept.merge_state, kept.mergeable) == ("", "")
        assert kept.additions == cached.additions
    said = asyncio.run(_controller_json(SimpleNamespace(app=None), WORK, card))
    assert [(p["ref"], p["read"]) for p in said["pull_requests"]] == [
        (LINK, True),
        (f"{WORK.repository}#9", False),
    ]

    # One the Controller alone links but the deck has cached shows its size and title on the
    # Result (#5948): only the Controller's links were never read from the cache.
    tenth = PR.replace("/7", "/10")
    ten = (f"{WORK.repository}#10", "MERGED")
    sized = _with_controller(
        work_facts(WORK, rows=rows, registered=registered),
        _view("completed", pulls=((LINK, "MERGED"), ten)),
        {**rows, tenth.lower(): _row("merged", title="Ten")},
        {},
    )
    last = sized.outputs[-1]
    assert (last.number, last.state, last.title) == (10, "merged", "Ten")
    assert (last.additions, last.deletions, last.files) == (40, 3, 2)
    # The status card does not list again a pull request the Result lists; one it does not
    # (#9, never read) stays.
    from fastapi.templating import Jinja2Templates

    from agentdeck.web import render

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    html = templates.get_template("partials/work_detail.html").render(
        section="status", detail=WorkDetail(card, None, ()), status=work_status(card)
    )
    assert f'data-controller-pull="{LINK}"' not in html
    assert f'data-controller-pull="{WORK.repository}#9"' not in html
    page = replace(card, outputs=card.outputs[:1])
    html = templates.get_template("partials/work_detail.html").render(
        section="status", detail=WorkDetail(page, None, ()), status=work_status(page)
    )
    assert f'data-controller-pull="{WORK.repository}#9"' in html


def test_it_works_records_the_live_check_and_wakes_with_no_close(tmp_path, monkeypatch):
    from agentdeck.web import routes_controller, routes_works

    app, gh, _ = _route_app(tmp_path, monkeypatch, lambda: _card(_view("checking live", TRY)))
    monkeypatch.setattr(routes_works, "_controller_runs", lambda request, ref: True)
    app.state.controller_views = {WORK.work_id: _view("checking live", TRY)}
    monkeypatch.setattr(cv, "managed", lambda config, repository: True)

    async def no_read(_app, ids):
        return None

    monkeypatch.setattr(cv, "read_views", no_read)
    woken = []

    async def wake(_request, work_id):
        woken.append(work_id)

    monkeypatch.setattr(routes_controller, "wake_controller", wake)

    response = _post(_client(app), TRIED_OK)

    assert response.status_code == 200 and "it works live" in response.text
    assert woken == [WORK.work_id] and gh.calls == []
    check = app.state.control_db.work_live_check(WORK.work_id)
    assert (check.result, check.note) == ("verified", "tried live by a person")

    # A replay of that press writes and wakes nothing, while it is still offered and after
    # the Controller moved on; it answers with what the press did.
    assert _post(_client(app), TRIED_OK).status_code == 200 and woken == [WORK.work_id]
    app.state.controller_views = {WORK.work_id: _view("completing")}
    replay = _post(_client(app), TRIED_OK)
    assert replay.status_code == 200 and "Already sent" in replay.text
    assert woken == [WORK.work_id]

    # Once the Controller no longer asks, a new press records nothing.
    again = _post(_client(app), TRIED_OK, action_id="press-0002")
    assert again.status_code == 409 and woken == [WORK.work_id]


def test_a_failed_read_shows_unknown_and_an_unmanaged_work_shows_nothing(monkeypatch):
    settings = SimpleNamespace(
        enabled=True, repositories=(SimpleNamespace(repository=WORK.repository),)
    )
    app = SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(work_controller=settings)))

    async def down(_app, _ids):
        raise OSError("no socket")

    monkeypatch.setattr(cv, "_call", down)
    asyncio.run(cv.read_views(app, [WORK.work_id, "github_issue:o/other#1"]))
    assert cv.view_of(app, WORK.work_id) == cv.unknown(cv.UNREACHABLE)
    assert cv.view_of(app, "github_issue:o/other#1") is None
    # A managed Work this process never asked about (an older row) keeps the deck's reading.
    assert cv.view_of(app, f"github_issue:{WORK.repository}#99") is None

    async def up(_app, ids):
        return {WORK.work_id: {"status": "working", "links": [LINK], "pulls": {}}}

    monkeypatch.setattr(cv, "_call", up)
    asyncio.run(cv.read_views(app, [WORK.work_id]))
    shown = cv.view_of(app, WORK.work_id)
    assert shown.known and shown.pulls == (cv.Pull(LINK),)


@pytest.mark.asyncio
async def test_the_works_chat_is_the_one_the_controller_started_on_its_current_leg(
    tmp_path, monkeypatch
):
    """#5886: ``/works/<id>/chat`` and the card's opening chat read the Controller's start,
    and follow a Continue by its chat id; a Work it never started opens its own page."""
    from datetime import UTC, datetime, timedelta

    from httpx import ASGITransport, AsyncClient
    from test_web import _switching_chat_app

    from agentdeck.chat_owners import controller_chat_link
    from agentdeck.web.routes_works import works_index_context
    from agentdeck.work_controller.store import WorkStore
    from agentdeck.work_overview import work_href

    app, chat, old_key, new_key, write = _switching_chat_app(tmp_path)
    state = app.state.app_state
    url = f"{work_href(WORK.work_id)}/chat"
    # A side chat joins the Work, so the overview lists it; being only the latest chat, it
    # opens after the Controller's own chat.
    side = "claude_code:test:side"
    recent = datetime.now(UTC) - timedelta(minutes=5)
    template = state.sessions[old_key]
    state.update_session(replace(template, key=side, session_id="side", last_activity=recent))
    monkeypatch.setattr(cv, "managed", lambda config, repository: True)

    async def no_read(_app, _ids):
        return None

    monkeypatch.setattr(cv, "read_views", no_read)
    app.state.controller_views = {WORK.work_id: _view("working")}

    async def card():
        await app.state.work_overview.refresh()
        cards = app.state.work_overview.overview.cards
        return next(c for c in cards if c.work_id == WORK.work_id)

    async def opened() -> str:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            response = await client.get(url)
        assert response.status_code == 303
        return response.headers["location"]

    issue = f"{WORK.repository}#{WORK.number}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        joined = await client.post(f"/api/sessions/{side}/issues", json={"issue": issue})
    assert joined.status_code == 200, joined.text
    assert controller_chat_link(state, WORK.repository, WORK.number) is None
    assert await opened() == work_href(WORK.work_id)
    assert (await card()).chat_key == side

    WorkStore(tmp_path / "budgets.db").record_started(WORK.work_id, "a1", old_key, chat.chat_id)
    assert controller_chat_link(state, WORK.repository, WORK.number) == (
        old_key,
        f"/chats/{chat.chat_id}",
    )
    assert await opened() == f"/chats/{chat.chat_id}"
    with monkeypatch.context() as patch:
        patch.setattr(type(state), "chat_identity_is_durable", False)
        assert await opened() == f"/sessions/{old_key}"
    built = await card()
    assert (built.main_chat, built.chat_key) == ((old_key, f"/chats/{chat.chat_id}"), old_key)
    assert built.chat_href == f"/chats/{chat.chat_id}"

    # A Continue: the same chat on a new leg, under a new session key.
    write("alt", "sid2", [("user", "asked on alt")])
    app.state.budget_db.append_chat_leg(old_key, new_key)
    assert controller_chat_link(state, WORK.repository, WORK.number) == (
        new_key,
        f"/chats/{chat.chat_id}",
    )
    assert await opened() == f"/chats/{chat.chat_id}"
    # The cached card is rebuilt: the link moved with no topic of this Work's.
    assert (await card()).chat_key == new_key

    # #5898: with no old registration left, the Controller's start alone keeps the Work
    # listed, once, on the front page and on ``/works``, its chat on the current leg.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        left = await client.delete(f"/api/sessions/{side}/issues", params={"issue": issue})
    assert left.status_code == 200, left.text
    state.update_session(replace(state.sessions[new_key], last_activity=recent))
    listed = await works_index_context(app, fresh=True)
    rows = [row.work_id for row in (*listed["active"], *listed["recent"])]
    assert rows.count(WORK.work_id) == 1
    assert (await card()).chat_key == new_key
    cards = app.state.work_overview.overview.cards
    assert [c.work_id for c in cards].count(WORK.work_id) == 1

    def groups() -> list[str]:
        front = app.state.work_overview.overview.front
        names = ("needs_you", "active", "waiting", "trying", "testing", "live", "finished")
        return [n for n in names if any(r.card.work_id == WORK.work_id for r in getattr(front, n))]

    # Its group is the one the Controller's status gives: working, then completed.
    assert front_row(await card(), current=True).section == IN_PROGRESS
    assert groups() and "finished" not in groups()
    store = WorkStore(tmp_path / "budgets.db")
    assert store.complete(WORK.work_id, store.links(WORK.work_id)[1], {})
    app.state.controller_views = {WORK.work_id: _view("completed")}
    # The deck closed its issue; Recently finished goes by that close time.
    closed = {"state": "closed", "closedAt": recent.isoformat(), "is_pr": False, "title": "t"}
    app.state.issues.cached_issues = lambda refs: {(WORK.repository, WORK.number): closed}
    assert front_row(await card(), current=True).section == FINISHED
    assert groups() == ["finished"]
    listed = await works_index_context(app, fresh=True)
    assert [row.work_id for row in listed["recent"]].count(WORK.work_id) == 1
    assert WORK.work_id not in [row.work_id for row in listed["active"]]
