"""A Work the Work Controller runs shows its last decision on every screen (#5826).

One table walks the statuses the Controller reaches and checks that the four places agree:
the front page's row (the messenger page lists the same rows), Needs you with its controls,
the Work page and the agent's Work read. Then the presses: Merge sends the Ready the page
showed, and an old page's "It works" is refused (#6257).
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from chat_rows import continue_chat, rests
from test_work_actions import _client, _post, _route_app
from test_work_attention import PR, WORK, _ask, _row

from agentdeck import work_chats, work_tree, work_waits
from agentdeck.agent_guide.first_message import write
from agentdeck.wake_on import KIND_PULL_REQUEST, KIND_TIME, WakeRequest
from agentdeck.web import routes_works, work_view
from agentdeck.web.routes_works import _controller_json
from agentdeck.web.work_view import WorkDetail, _linked_output, _with_controller
from agentdeck.work import WorkRef
from agentdeck.work_actions import (
    LABELS,
    MERGE,
    RETIRED_ACTIONS,
    START_AGAIN,
    TRIED_OK,
    buttons,
)
from agentdeck.work_attention import (
    NEEDS_ANSWER,
    READY_FOR_MERGE,
    RELEASE_BLOCKED,
    UNSTARTED,
    operator_attention,
)
from agentdeck.work_controller import view as cv
from agentdeck.work_controller.policy import START_FAILED
from agentdeck.work_date import WorkDate, waiting_text
from agentdeck.work_facts import Registration, work_facts
from agentdeck.work_overview import WorkChat, _card_waits, build_work_card
from agentdeck.work_story import (
    ACTIVE,
    AGENT_IDLE,
    ATTENTION,
    FINISHED,
    IDLE,
    IN_PROGRESS,
    NEEDS_YOU,
    PERSON_STEPS,
    STOPPED_LINE,
    YOUR_TURN,
    FrontSections,
    first_sentence,
    front_row,
    front_sections,
    work_status,
)
from agentdeck.work_waits import Wait

LINK = f"{WORK.repository}#7"
_NOW = datetime(2026, 12, 19, tzinfo=UTC)
PARKED = Wait(work_waits.NOBODY, work_waits.PARKED, "Parked until you write")


def _flat(text: str) -> str:
    """Its paragraphs, each on one line."""
    return "\n\n".join(" ".join(part.split()) for part in text.split("\n\n"))



def _of(wait):
    """A card's waits with this wake-on alone, or none."""
    return () if wait is None else (work_waits.of_wake_on(wait),)


def _own(record=None, attention=(), job_pending=False, open_parts=False):
    return tuple(
        _card_waits(record, attention, job_pending=job_pending, open_parts=open_parts)
    )


def _soon():
    until = datetime.now(UTC) + timedelta(minutes=2)
    return Wait(work_waits.AGENT, work_waits.HANDOVER, "a message on its way to it", until=until)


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
ACTION = (cv.LIVE_ACTION, WORK.work_id, "owner", "Sign in and reply.")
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
        "start-refused",
        _view("blocked", (START_FAILED, WORK.work_id, "owner", "no folder. Try the start again")),
        NEEDS_YOU,
        RELEASE_BLOCKED,
        ((START_AGAIN, ""),),
    ),
    (
        "working",
        _view("working", ("needs Ready", WORK.work_id, "agent", "report Ready")),
        NEEDS_YOU,
        NEEDS_ANSWER,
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
    # The agent works on after the Ready (#6126): no Merge until it stops.
    (
        "merge-press-agent-working",
        replace(_view("waiting for Merge", PRESS, ready=3), agent_working=True),
        IN_PROGRESS,
        None,
        (),
    ),
    (
        "early-merge-agent-working",
        replace(
            _view("in review", ("review pending", LINK, "deck", "wait"), ready=3),
            early_merge=True,
            agent_working=True,
        ),
        IN_PROGRESS,
        None,
        (),
    ),
    # The agent works on the owner's answer to its request before the live check (#6257).
    ("live-action", _view("blocked", ACTION), NEEDS_YOU, NEEDS_ANSWER, ()),
    (
        "live-action-agent-working",
        replace(_view("blocked", ACTION), agent_working=True),
        IN_PROGRESS,
        None,
        (),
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
    found = buttons(card, attention, page=True)

    # The front row and Needs you.
    assert row.section == section
    assert (attention.category if attention else None) == category
    assert tuple((b.action, b.confirmed) for b in found) == shown
    # Merge is a retired press unless the Controller answers it (#5826).
    assert not {b.action for b in found if b.action != MERGE} & RETIRED_ACTIONS
    if not view.known:
        headline = "Unknown"
    elif any(b.cause == UNREAD[0] for b in view.blockers):
        headline = "Deck can’t read a pull request"
    elif status.kind == AGENT_IDLE:
        headline = "Waiting for the agent"
    elif status.kind == YOUR_TURN:
        headline = "Agent stopped"
    elif view.press_held or view.action_held:
        headline = "Working"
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

    detail = WorkDetail(card, None, ())
    html = templates.get_template("partials/work_detail.html").render(
        section="status", detail=detail, status=status
    )
    for action, confirmed in shown:
        assert action not in (MERGE, START_AGAIN) or f'data-front-action="{action}"' in html
        if action == MERGE:
            assert f'name="confirmed" value="{confirmed}"' in html
    if not any(action == MERGE for action, _ in shown):
        assert 'data-front-action="merge"' not in html
    if view.early_merge and not view.agent_working:
        assert "Merge when ready" in html
        assert 'name="confirmed" value="3"' in html
    assert f'data-work-controller="{view.status if view.known else "unknown"}"' in html
    # The owner's blockers in the status box, but the one it says in words (#5899, #5948); what
    # others act on is in the ⋯ panel (#6070).
    lead = view.lead
    more = _page(card, "more")
    if lead is not None and status.kind == YOUR_TURN:
        assert lead.cause in more  # the top says what the agent said last (#6106)
    elif lead is not None:
        assert lead.cause in status.summary or lead.next_step in status.summary
    for blocker in view.blockers:
        listed = f'data-blocker-cause="{blocker.cause}" data-blocker-party="{blocker.party}"'
        owners = blocker.party == "owner"
        held = view.agent_working and blocker.cause in cv.HELD_WHILE_WORKING
        assert (listed in html) == (owners and blocker != lead and not held)
        assert (listed in more) == (not owners)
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

    def shown(view, working, **changed):
        card = replace(_card(view), working_count=working, **changed)
        status = work_status(card)
        sections = front_sections([front_row(card, current=True)])
        return status, sections

    agent = _view("working", FAILED)
    status, sections = shown(agent, 0, waits=(_soon(),))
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
    # Not "Blocked" either while the agent is on it (#6070).
    assert shown(_view("blocked", FAILED), 1)[0].headline == "Working"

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


def test_an_idle_agents_wake_up_is_what_its_work_says():
    """#6076: an agent that set itself a wake-up is not stuck, and its Work says what it waits
    for; a chat at work, the owner's or the deck's turn say what they did before."""
    at = datetime.now().astimezone() + timedelta(days=1)
    timed = WakeRequest(
        id="w",
        session_key="claude_code:alt:one",
        chat_id="claude_code:alt:one",
        kind=KIND_TIME,
        repository="",
        deadline=at.timestamp(),
        note="the first refresh after the deploy",
    )
    merge = replace(timed, kind=KIND_PULL_REQUEST, repository="o/r", number=5, note="")

    def shown(view, wait, working=0):
        card = replace(_card(view), waits=_of(wait), working_count=working)
        return work_status(card), front_row(card, current=True)

    approval = replace(timed, note="workspace approval")
    pending = ("waiting to check live", WORK.work_id, "agent", "workspace approval")
    action = ("action needed before live check", WORK.work_id, "owner", "Sign in and reply.")
    for blocker, tone in ((pending, IDLE), (action, ATTENTION)):
        view = _view("blocked", blocker, pulls=((LINK, "merged"),))
        card = replace(_card(view, rows={PR.lower(): _row("merged")}), waits=_of(approval))
        html = _page(card)
        assert work_status(card).tone == tone
        assert blocker[-1] in html and blocker[-1] in front_row(card, current=True).reason
        assert 'value="tried_ok"' not in html and "It works" not in html
        assert "Release blocked" not in html
        assert "reply.." not in html
        if blocker == pending:
            other = replace(card, waits=_of(timed))
            assert "workspace approval" in front_row(other, current=True).reason
            assert timed.note in _page(other)
            stopped = replace(
                card, waits=(), said="Open the app.", said_more="Turn on notifications."
            )
            page = _page(stopped)
            assert "No check is scheduled" in page
            assert "Open the app. Turn on notifications." in page
            assert "workspace approval" in _page(replace(card, working_count=1))
    agent = _view("working", FAILED)
    for wait, said in (
        (timed, f"{waiting_text(at, at - timedelta(days=1))}: the first refresh after the deploy."),
        (merge, "For pull request o/r#5."),
    ):
        status, row = shown(agent, wait)
        assert (status.headline, status.kind, status.tone) == ("Waiting", AGENT_IDLE, IDLE)
        assert (status.summary, status.next) == (said, "")
        assert row.reason == said.rstrip(".") and front_sections([row]).waiting == (row,)
        assert said in _page(replace(_card(agent), waits=_of(wait)))
    for view, working in (
        (agent, 1),
        (_view("blocked", FAILED, CLOSED), 0),
        (_view("in review", TESTS), 0),
        (_view("", known=False, why=cv.COLD), 0),
    ):
        (status, row), (was, row_was) = shown(view, timed, working), shown(view, None, working)
        assert (status, row.reason, row.section) == (was, row_was.reason, row_was.section)


def test_an_idle_agents_background_run_is_what_its_work_says():
    """#6429: a command the agent left running wakes it, so its Work waits for that by name;
    whatever comes before an agent's wait still does."""
    until = datetime.now(UTC) + timedelta(hours=1)
    run = Wait("program", work_waits.COMMAND, "its background run: Compare both versions",
               until=until)
    said = "For its background run: Compare both versions."

    def shown(view, **changed):
        card = replace(_card(view), **{"waits": (run,), **changed})
        return work_status(card), front_row(card, current=True), card

    agent = _view("working", FAILED)
    status, row, card = shown(agent)
    assert (status.headline, status.kind, status.tone) == ("Waiting", AGENT_IDLE, IDLE)
    assert (status.summary, status.next, status.you) == (said, "", "Nothing needed")
    sections = front_sections([row])
    assert sections.waiting == (row,) and sections.active == () and row.reason == said[:-1]
    assert said in _page(card)
    # A failed live check stays readable behind it.
    live = ("live check failed", WORK.work_id, "agent", "fix the export")
    status, _, card = shown(_view("blocked", live, pulls=((LINK, "merged"),)))
    assert status.summary == said and "fix the export" in status.summary_more
    # Steps for the person come first and name the run.
    status, row, _ = shown(agent, person_items=("Log in.",))
    assert (status.kind, status.detail, row.section) == (
        PERSON_STEPS, f"Waiting f{said[1:]}", NEEDS_YOU
    )
    wait = WakeRequest(
        id="w", session_key="claude_code:alt:one", chat_id="claude_code:alt:one",
        kind=KIND_PULL_REQUEST, repository="o/r", number=5, deadline=0.0,
    )
    for view, changed in (
        (agent, {"working_count": 1}),
        (agent, {"waits": _of(wait)}),
        (agent, {"waits": (PARKED,), "parked_label": True}),
        (agent, {"attention": (_ask(),)}),
        (_view("blocked", FAILED, CLOSED), {}),
        (_view("in review", TESTS), {}),
    ):
        waits = changed.pop("waits", ())
        both = shown(view, waits=work_waits.ordered((run, *waits)), **changed)[0]
        assert both == shown(view, waits=waits, **changed)[0]


def test_a_stopped_agent_that_nothing_will_wake_is_the_persons_turn():
    """#6106, #6346: an agent that could not go on needs help, and the line says so before what
    it said last. While something will wake the agent, or the person or
    the deck already has the next step, the Work says what it did before."""
    said = {"said": "Open the app on your phone.", "said_more": "Then turn on notifications."}
    draft = _view("blocked", ("draft", LINK, "agent", ""), ("needs Ready", LINK, "agent", ""))

    def shown(view, **changed):
        card = replace(_card(view), **{**said, **changed})
        return work_status(card), front_row(card, current=True), card

    status, row, card = shown(draft)
    assert (status.headline, status.kind, status.tone) == ("Agent stopped", YOUR_TURN, ATTENTION)
    assert status.summary == f"{STOPPED_LINE}."
    assert status.summary_more == f"{said['said']} {said['said_more']}"
    assert (row.section, row.attention.category) == (NEEDS_YOU, NEEDS_ANSWER)
    assert row.attention.label == "Agent stopped"
    assert row.attention.reason == f"{STOPPED_LINE}: Open the app on your phone"
    assert work_chats._says(row, work_chats.state_of(row))[0].startswith(STOPPED_LINE)
    html = _page(card)
    assert all(words in html for words in said.values()) and "parked" in html
    # A chat that wrote nothing readable still counts.
    _, row, _ = shown(draft, said="", said_more="")
    assert row.attention.reason == STOPPED_LINE

    wait = WakeRequest(
        id="w", session_key="claude_code:alt:one", chat_id="claude_code:alt:one",
        kind=KIND_PULL_REQUEST, repository="o/r", number=5, deadline=0.0,
    )
    date = WorkDate(WORK.work_id, "", datetime.now(UTC) + timedelta(days=3))
    # Stopped by a usage limit, and the deck's own retry is still to come.
    recovering = replace(_ask(), asks=False, question="", interaction="", recovering=True)
    for view, changed in (
        (draft, {"working_count": 1}),
        (draft, {"waits": _of(wait)}),
        (draft, {"attention": (recovering,), "waits": _own(attention=(recovering,))}),
        (draft, {"waits": _own(open_parts=True)}),
        (draft, {"waits": (PARKED,), "parked_label": True}),
        (draft, {"waits": _own({"labels": ["scheduled"]}), "scheduled": True}),
        (draft, {"date": date}),
        # The deck itself starts it again: a message on its way, or the next restart (#6257).
        (draft, {"waits": (_soon(),)}),
        (_view("in review", TESTS), {}),
    ):
        status, row, _ = shown(view, **changed)
        assert row.section != NEEDS_YOU, changed
    # The owner's own press comes first.
    for soon in ((), (_soon(),)):
        status, row, _ = shown(_view("blocked", PRESS, ready=3), waits=soon)
        assert status.kind != YOUR_TURN and row.attention.category == READY_FOR_MERGE
        # So does a question the agent left open.
        _, row, _ = shown(draft, attention=(_ask(),), waits=soon)
        assert (row.section, row.attention.category) == (NEEDS_YOU, NEEDS_ANSWER)


def test_steps_listed_for_the_person_need_them_whatever_else_the_work_waits_for():
    """#6346, the owner's pick: a listed step is Needs answer with the step as its line, also
    beside a wait. A working agent, a parked Work and the owner's own press come first."""
    wait = WakeRequest(
        id="w", session_key="claude_code:alt:one", chat_id="claude_code:alt:one",
        kind=KIND_PULL_REQUEST, repository="o/r", number=5, deadline=0.0,
    )
    draft = _view("blocked", ("draft", LINK, "agent", ""))
    steps = {"person_items": ("Log in to the console.", "Is the list right?")}

    def shown(view, **changed):
        card = replace(_card(view), said="All done.", **{**steps, **changed})
        return work_status(card), front_row(card, current=True), card

    for changed in ({}, {"waits": _of(wait)}):
        status, row, card = shown(draft, **changed)
        assert (status.kind, status.tone) == (PERSON_STEPS, ATTENTION)
        assert (row.section, row.attention.category) == (NEEDS_YOU, NEEDS_ANSWER)
        assert row.attention.label == "Needs answer"
        assert row.attention.reason == "Log in to the console (+1 more)"
        assert "Is the list right?" in _page(card)
        assert bool(status.detail) == bool(changed)  # what else it waits for stays named
    # Any other wait is named under the step too, the wake-on first.
    for view, changed, named in (
        (_view("in review", TESTS), {}, "tests running"),
        (draft, {"waits": _own(job_pending=True)}, "Waiting for its queued job."),
        (draft, {"waits": _own(open_parts=True)}, "Waiting for its open sub-issues."),
        (_view("in review", TESTS), {"waits": _of(wait)}, "Waiting for "),
    ):
        status, _row_shown, card = shown(view, **changed)
        assert status.kind == PERSON_STEPS and named in status.detail
        assert status.detail in _page(card)
    assert shown(draft, person_items=("Log in.",))[1].attention.reason == "Log in"
    for changed in ({"working_count": 1}, {"parked_label": True}):
        assert shown(draft, **changed)[0].kind != PERSON_STEPS
    held = WorkDate(WORK.work_id, "", datetime.now(UTC) + timedelta(days=3))
    assert shown(draft, date=held)[1].section != NEEDS_YOU  # its date holds the steps too
    pressed = shown(_view("blocked", PRESS, ready=3))[1]
    assert pressed.attention.category == READY_FOR_MERGE


@pytest.mark.parametrize("held_by", ["date", "parked"])
def test_steps_that_surface_after_a_hold_give_one_notice_and_one_wake(tmp_path, held_by):
    """#6346: the chat has been quiet for days when the date passes or ``parked`` comes off.
    Old steps read again after a deploy or a Controller restart tell nobody."""
    from agentdeck.db import Db
    from agentdeck.wake_on import WakeOnService, parse_request

    now = datetime.now(UTC)
    until = now - timedelta(seconds=1)
    draft = _view("blocked", ("draft", LINK, "agent", ""))
    card = replace(
        _card(draft), person_items=("Log in.",), last_activity=now - timedelta(days=2)
    )
    hold = {
        "date": {"date": WorkDate(WORK.work_id, "set", now + timedelta(days=1))},
        "parked": {"parked_label": True, "waits": (PARKED,)},
    }[held_by]
    app = SimpleNamespace(state=SimpleNamespace(control_db=Db(tmp_path / "control.sqlite3")))
    app.state.control_db.start_work_stops(now - timedelta(days=9))
    woken, sent, notices = [], set(), []
    wakes = WakeOnService(
        tmp_path / "hooks",
        schedule=lambda message: woken.append(message) or message,
        message_exists=lambda found: any(m.id == found for m in woken),
        clock=lambda: (now - timedelta(days=3)).timestamp(),
        present=lambda request: True,
    )
    wakes.register("claude_code:alt:deck", "chat:deck", **parse_request(needs_you="all"))

    def tick(card, at, dates=None):
        rows = work_view._mark_stops(app, [front_row(card, current=True)], at, dates=dates)
        needing = tuple(row for row in rows if row.section == NEEDS_YOU)
        view = SimpleNamespace(front=FrontSections(needs_you=needing), degraded=())
        sends, kept = work_view.needs_you_pushes(view, sent, now=at)
        notices.extend(sends)
        sent.clear()
        sent.update(kept)
        wakes.needs_you(
            work_view.needs_you_stops(view), quiet=work_view.quiet_turns(view, at)
        )
        return len(notices), len(woken)

    assert tick(replace(card, **hold), now - timedelta(minutes=1)) == (0, 0)
    passed = {WORK.work_id: WorkDate(WORK.work_id, "set", until)} if held_by == "date" else {}
    assert tick(card, now, passed) == (1, 1)
    assert "Log in" in notices[0].body
    assert tick(card, now + timedelta(minutes=1)) == (1, 1)
    # A Controller restart reads unknown, then the same steps an hour later.
    later = now + timedelta(hours=1)
    assert tick(replace(card, controller=cv.unknown("restarting")), later) == (1, 1)
    assert tick(card, later) == (1, 1)
    # So does a list that could not be read right after a deploy.
    assert tick(replace(card, person_items=(), waits=_own(job_pending=True)), later) == (1, 1)
    assert tick(card, later) == (1, 1)


@pytest.mark.asyncio
async def test_a_stopped_agent_is_asked_once_before_its_work_reads_as_stopped(
    tmp_path, monkeypatch
):
    """#6346: the deck asks an agent that stopped with nothing recorded what it waits for, one
    message per stop, and the Work needs the person only when that did not help."""
    from httpx import ASGITransport, AsyncClient
    from test_web import _switching_chat_app

    from agentdeck.deck_notices import STOPPED_PREFIX

    app, _chat, key, _new, _write = _switching_chat_app(tmp_path)
    rests(app, key)
    state, db, service = app.state.app_state, app.state.budget_db, app.state.work_overview
    app.state.config.inject.enabled = True
    monkeypatch.setattr(cv, "managed", lambda config, repository: True)
    monkeypatch.setattr(
        work_view, "controller_chat_link", lambda *_args, **_held: (key, "/chat")
    )

    async def no_read(_app, _ids):
        return None

    monkeypatch.setattr(cv, "read_views", no_read)
    draft = _view("blocked", ("draft", LINK, "agent", ""), ("needs Ready", LINK, "agent", ""))
    app.state.controller_views = {WORK.work_id: draft}
    now = datetime.now(UTC)

    def chat(at, role="agent", prompt="do it", **changed):
        state.update_session(replace(
            state.sessions[key], last_activity=at, last_message_at=at, last_role=role,
            last_prompt=prompt, **changed,
        ))

    def asks():
        with db._conn:
            rows = db._conn.execute(
                "SELECT message FROM scheduled_messages WHERE id LIKE 'work-stopped:%'"
            ).fetchall()
        return [row[0] for row in rows]

    async def shown():
        """The Work's kind on the front page once its stop has lasted a minute."""
        app.state.work_turn_seen = {WORK.work_id: now - timedelta(minutes=30)}
        await service.refresh()
        front = service.overview.front
        (row,) = (*front.needs_you, *front.active, *front.waiting)
        return row.status.kind

    chat(now - timedelta(minutes=2))
    issue = f"{WORK.repository}#{WORK.number}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        joined = await client.post(f"/api/sessions/{key}/issues", json={"issue": issue})
    assert joined.status_code == 200, joined.text

    # Sending turned off (staging), a failed turn, an old stop: nothing is asked.
    app.state.config.inject.enabled = False
    assert (await shown(), asks()) == (YOUR_TURN, [])
    app.state.config.inject.enabled = True
    chat(now - timedelta(minutes=2), turn_failed=True)
    assert (await shown(), asks()) == (YOUR_TURN, [])
    chat(now - work_view.STOPPED_ASK_LIMIT - timedelta(minutes=1), turn_failed=False)
    assert (await shown(), asks()) == (YOUR_TURN, [])

    # A pass that could not read the steps keeps the last list and asks nobody.
    chat(now - timedelta(minutes=2))
    control = app.state.control_db
    control.set_person_steps(WORK.work_id, "chat-1", ["log in"], [])
    assert await shown() == PERSON_STEPS
    with monkeypatch.context() as broken:
        def unreadable():
            raise OSError("locked")

        broken.setattr(control, "person_steps", unreadable)
        assert await shown() == PERSON_STEPS
        app.state.person_steps_read = {}
        assert (await shown(), asks()) == (AGENT_IDLE, [])
    control.set_person_steps(WORK.work_id, "chat-1", [], [])

    # Asked once, over two passes; the Work still waits for its agent.
    assert await shown() == AGENT_IDLE
    assert await shown() == AGENT_IDLE
    (text,) = asks()
    assert text.startswith(STOPPED_PREFIX) and issue in text
    assert '{"after_minutes": <n>, "waiting_for"' in text and '{"steps": ["<one step>"]}' in text

    # Unsent, it goes only while the chat is as it was.
    row = SimpleNamespace(id=f"work-stopped:c:{(now - timedelta(minutes=2)).isoformat()}")
    assert work_view.stopped_ask_wanted(row, state.sessions[key])
    assert not work_view.stopped_ask_wanted(row, replace(state.sessions[key], thinking=True))
    chat(now - timedelta(minutes=1), prompt="go on")
    assert not work_view.stopped_ask_wanted(row, state.sessions[key])
    assert work_view.stopped_ask_wanted(SimpleNamespace(id="other"), state.sessions[key])

    # Its two minutes as a message on its way (#6257) are over.
    with db._conn:
        db._conn.execute(
            "UPDATE scheduled_messages SET due_at = ?, updated_at = ?",
            ((now - timedelta(minutes=3)).isoformat(),) * 2,
        )
    # The message is in the chat and not answered: until the limit the Work waits.
    chat(now - timedelta(minutes=1), role="user", prompt=text)
    assert await shown() == AGENT_IDLE
    chat(now - work_view.STOPPED_ASK_LIMIT, role="user", prompt=text)
    assert await shown() == YOUR_TURN
    # Answered with nothing recorded: it could not go on, and it is not asked again.
    chat(now - timedelta(seconds=90), prompt=text)
    assert (await shown(), len(asks())) == (YOUR_TURN, 1)
    # Answered with a step for the person.
    control.set_person_steps(WORK.work_id, "chat-1", ["log in"], [])
    assert (await shown(), len(asks())) == (PERSON_STEPS, 1)
    control.set_person_steps(WORK.work_id, "chat-1", [], [])
    # Somebody else wrote and it stopped again: a new stop, one more ask.
    chat(now - timedelta(seconds=80), prompt="go on")
    assert (await shown(), len(asks())) == (AGENT_IDLE, 2)
    with db._conn:
        db._conn.execute(
            "UPDATE scheduled_messages SET due_at = ?, updated_at = ?",
            ((now - timedelta(minutes=3)).isoformat(),) * 2,
        )

    # Out of time, the stop is dated now, so a listener who came after the reply hears of it.
    chat(now - work_view.STOPPED_ASK_LIMIT, prompt="go on")
    assert await shown() == YOUR_TURN
    assert service.overview.front.needs_you[0].stopped_at >= now


def test_one_chat_with_several_stopped_works_gets_one_message():
    """#6346: named in one ask; none when something came to the chat after the pass read it."""
    last = datetime.now(UTC)
    session = SimpleNamespace(key="k", thinking=False, state_unknown=False, last_message_at=last)
    sent = {}
    outbox = SimpleNamespace(
        exists=lambda found: found in sent, schedule=lambda m: sent.update({m.id: m})
    )
    state = SimpleNamespace(
        sessions={"k": session}, chat_identity_key=lambda key: "chat", told=lambda found: found
    )
    app = SimpleNamespace(state=SimpleNamespace(app_state=state, scheduled_messages=outbox))
    cards = [
        SimpleNamespace(ask_stopped=last, main_chat=("k",), source_label=f"o/r#{n}")
        for n in (2, 1)
    ]
    work_view.ask_stopped_agents(app, cards, degraded=("jobs",))
    assert not sent
    work_view.ask_stopped_agents(app, cards, degraded=())
    work_view.ask_stopped_agents(app, cards, degraded=())
    (message,) = sent.values()
    assert message.chat_id == "chat" and "on o/r#1, o/r#2, so" in message.text
    sent.clear()
    session.last_message_at = last + timedelta(seconds=1)
    work_view.ask_stopped_agents(app, cards, degraded=())
    assert not sent


@pytest.mark.asyncio
async def test_a_stopped_agent_the_deck_is_about_to_start_again_asks_nothing(
    tmp_path, monkeypatch
):
    """#6257: a deck message on its way to the chat, or a registered restart wake-up, is the
    Work's next step until its limit passes or the agent has answered the message."""
    import httpx
    from httpx import ASGITransport, AsyncClient
    from test_web import _switching_chat_app

    from agentdeck.config import RestartNudgeConfig
    from agentdeck.restart_nudge import RestartNudgeRegistry
    from agentdeck.scheduled_messages import ScheduledMessage

    app, _chat, key, _new, _write = _switching_chat_app(tmp_path)
    rests(app, key)
    state, db, service = app.state.app_state, app.state.budget_db, app.state.work_overview
    settings = RestartNudgeConfig(file=str(tmp_path / "restart-nudge.json"))
    app.state.config = app.state.config.model_copy(update={"restart_nudge": settings})
    monkeypatch.setattr(cv, "managed", lambda config, repository: True)

    async def no_read(_app, _ids):
        return None

    monkeypatch.setattr(cv, "read_views", no_read)
    draft = _view("blocked", ("draft", LINK, "agent", ""), ("needs Ready", LINK, "agent", ""))
    app.state.controller_views = {WORK.work_id: draft}
    now = datetime.now(UTC)

    def said(at):
        old = state.sessions[key]
        state.update_session(
            replace(old, last_activity=at, last_message_at=at, last_role="agent")
        )

    async def shown():
        """The front page's group, and when a pass runs with nobody looking."""
        await service.refresh()
        front = service.overview.front
        groups = [
            name
            for name in ("needs_you", "active", "waiting")
            if any(row.card.work_id == WORK.work_id for row in getattr(front, name))
        ]
        return groups, service._work_deadline

    def near(at, wanted):
        return at is not None and abs((at - wanted).total_seconds()) < 30

    said(now - timedelta(minutes=5))
    issue = f"{WORK.repository}#{WORK.number}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        joined = await client.post(f"/api/sessions/{key}/issues", json={"issue": issue})
    assert joined.status_code == 200, joined.text

    # A stop is the person's turn once it has lasted a minute, not before; the pass at its end
    # runs with nobody looking.
    def a_minute_later():
        seen = app.state.work_turn_seen
        seen[WORK.work_id] -= timedelta(seconds=61)

    async def listed_row():
        """The same Work's row in Recently created and in a search's answer."""
        snapshot = await work_view.gather_pass_off_loop(app)
        work = snapshot.projection.get(WORK)
        item = SimpleNamespace(ref=WORK, work=work, live=True)
        (row,) = routes_works._page_rows(app, snapshot, [], [item])
        return row.status.kind

    said(now)
    groups, deadline = await shown()
    assert groups == ["waiting"] and near(deadline, now + timedelta(minutes=1))
    assert await listed_row() == AGENT_IDLE
    said(now - timedelta(minutes=5))
    assert (await shown())[0] == ["waiting"]
    a_minute_later()
    assert await shown() == (["needs_you"], None)
    assert await listed_row() == YOUR_TURN
    # One the front page let go stopped long ago: opened from a list, it is not held.
    points = app.state.work_status_points
    kept = points[WORK.work_id]
    app.state.work_turn_seen = {}
    points[WORK.work_id] = replace(kept, section="gone", kind="")
    assert await listed_row() == YOUR_TURN and not app.state.work_turn_seen
    points[WORK.work_id] = kept
    # Once listed it stays, in a new web process too.
    app.state.work_status_points = None
    app.state.work_turn_seen = None
    assert await shown() == (["needs_you"], None)

    # The message is handed over; its turn does not show as running yet.
    chat_id = state.chat_identity_key(key)
    db.record_scheduled_message(ScheduledMessage("m", chat_id, "deployed", now, now))
    db.claim_scheduled_message("m")
    db.settle_scheduled_message("m", "delivered")
    groups, deadline = await shown()
    assert groups == ["waiting"] and near(deadline, now + timedelta(minutes=2))
    # The agent answered and stopped again: a new minute starts, though an old pass had seen
    # a stop before that turn.
    said(datetime.now(UTC) + timedelta(seconds=1))
    app.state.work_turn_seen = {WORK.work_id: now - timedelta(minutes=5)}
    groups, deadline = await shown()
    assert groups == ["waiting"] and near(deadline, now + timedelta(minutes=1))
    said(now - timedelta(seconds=61))
    with db._conn:
        db._conn.execute(
            "UPDATE scheduled_messages SET due_at = ?, updated_at = ?",
            ((now - timedelta(seconds=90)).isoformat(),) * 2,
        )
    assert await shown() == (["needs_you"], None)
    # Unanswered, it counts for two minutes and no longer.
    said(now - timedelta(minutes=5))
    assert (await shown())[0] == ["waiting"]
    with db._conn:
        db._conn.execute(
            "UPDATE scheduled_messages SET due_at = ?, updated_at = ?",
            ((now - timedelta(minutes=3)).isoformat(),) * 2,
        )
    assert (await shown())[0] == ["waiting"]  # nothing wakes it now, for less than a minute
    a_minute_later()
    assert await shown() == (["needs_you"], None)

    # It asked to be woken by the next restart: at most an hour.
    registry = RestartNudgeRegistry(settings.path, ttl_s=settings.ttl_s)
    registry.register(key)
    groups, deadline = await shown()
    assert groups == ["waiting"] and near(deadline, now + timedelta(minutes=60))
    first = settings.path.stat()
    registry.register(key, now=(now - timedelta(minutes=61)).timestamp())
    # Both writes in one tick of a coarse file clock: the second is still read (#6292).
    os.utime(settings.path, ns=(first.st_atime_ns, first.st_mtime_ns))
    assert (await shown())[0] == ["waiting"]
    a_minute_later()
    assert await shown() == (["needs_you"], None)

    # Its job runs; one failed read of the queue is not a stop, and leaves no clock running.
    answers = {"up": True}

    def runtime(request):
        if not answers["up"]:
            return httpx.Response(503)
        job = {"id": "j", "state": "running", "session_key": key, "work_id": WORK.work_id}
        return httpx.Response(200, json={"jobs": [job], "evidence": []})

    app.state.runtime_http = httpx.AsyncClient(
        transport=httpx.MockTransport(runtime), base_url="http://runtime"
    )
    assert await shown() == (["waiting"], None)
    answers["up"] = False
    groups, deadline = await shown()
    assert groups == ["waiting"] and deadline is not None
    answers["up"] = True
    assert await shown() == (["waiting"], None)
    assert WORK.work_id not in app.state.work_turn_seen


@pytest.mark.parametrize("why", [cv.COLD, cv.UNREACHABLE, cv.NOT_RUN])
def test_an_unknown_status_is_working_only_while_a_chat_runs(why):
    """#5883: no decision to show is never Working by itself. With no chat running a turn
    the Work waits, on the chat list too; with one running it is Working."""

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
    # With the Controller's status unknown (a restart, a failed read), the question stays in
    # Needs you, and no control that needs the Controller's decision is offered.
    for view in (_view("", known=False, why=cv.UNREACHABLE), _view("", known=False, why=cv.COLD)):
        cold = _card(view, attention=(_ask(),))
        row = front_row(cold, current=True)
        assert row.section == NEEDS_YOU and row.attention.category == NEEDS_ANSWER
        assert MERGE not in {b.action for b in buttons(cold, row.attention)}
    # The blocker's words never show the Work's own id.
    assert "github_issue:" not in work_status(_card(_view("blocked", PRESS, ready=3))).summary


@pytest.mark.parametrize("early", [False, True], ids=["press", "early"])
@pytest.mark.parametrize(
    ("chat", "offered"),
    [
        ({"working": True}, False),
        ({"working": False}, True),
        ({"working": True, "reviewer": True}, True),
        ({"working": True, "delegated": True}, True),
        ({"working": True, "background": True}, True),
    ],
    ids=["agent", "stopped", "reviewer", "helper", "background"],
)
def test_merge_is_offered_only_while_the_works_own_agent_is_not_working(chat, offered, early):
    """#6126: a change asked for after the Ready takes Merge away until the agent stops. A
    reviewer at work leaves Merge when ready (#6008)."""
    view = _view("waiting for Merge", *(() if early else (PRESS,)), ready=3)
    view = replace(view, early_merge=early)
    facts = _with_controller(
        work_facts(WORK, rows={PR.lower(): _row()}, registered=ONE_PULL), view
    )
    one = WorkChat("c", "k", "Chat", "/chats/c", last_activity=_NOW, evidence=(), **chat)
    idle = WorkChat("d", "l", "Old", "/chats/d", False, _NOW, ())
    card = build_work_card(WORK, issue=None, title="Work", facts=facts, chats=(idle, one))

    status = work_status(card)
    found = buttons(card, operator_attention(card, status), page=True)
    assert (MERGE in {b.action for b in found}) is offered
    assert (front_row(card, current=True).section == NEEDS_YOU) is (offered and not early)
    # Hiding it is not finishing: the Controller's blockers stay whole, so Close is not offered.
    assert card.controller.blockers == view.blockers


def test_a_live_check_request_is_back_when_the_agent_stops_without_a_new_result():
    """#6257: the answer starts the agent's turn, which clears the request from Needs you; it
    is there again if that turn records nothing."""
    facts = _with_controller(
        work_facts(WORK, rows={PR.lower(): _row("merged")}, registered=ONE_PULL),
        _view("blocked", ACTION),
    )
    sections = []
    for working in (False, True, False):
        chat = WorkChat("c", "k", "Chat", "/chats/c", working, _NOW, ())
        card = build_work_card(WORK, issue=None, title="Work", facts=facts, chats=(chat,))
        sections.append(front_row(card, current=True).section)
    assert sections == [NEEDS_YOU, IN_PROGRESS, NEEDS_YOU]


def _page(card, section="status", tree=None):
    from fastapi.templating import Jinja2Templates

    from agentdeck.web import render

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    detail = WorkDetail(card, operator_attention(card, work_status(card)), (), tree=tree)
    return templates.get_template("partials/work_detail.html").render(
        section=section, detail=detail, status=work_status(card)
    )


@pytest.mark.parametrize("reply", ["I approve the spec.", "Please revise the proposal."])
def test_spec_approval_question_takes_priority_over_opening_a_pull(tmp_path, monkeypatch, reply):
    from test_work_story import _app, _insight, _interaction

    from agentdeck.config import WorkControllerRepository
    from agentdeck.models import TranscriptEvent
    from agentdeck.web.work_view import _attention

    repo = WorkControllerRepository(repository=WORK.repository)
    question = "Do you approve this spec for implementation?"
    for issue in (WORK.work_id, ""):
        brief = _flat(write(issue, repo, branch="agent/example"))
        assert "Only after publication" in brief and "Only explicit approval" in brief
        assert question in brief
        # #6042: the spec opens with a part the owner can decide from.
        assert 'fold the rest under "Details for the agent"' in brief
        assert "$AGENTDECK_URL/api/guide/plan-check" in brief
        assert "Put the short part in the question." in brief
    from agentdeck.work_controller.policy import NO_PULL_STEP

    missing = ("no pull request", WORK.work_id, "agent", NO_PULL_STEP)
    card = _card(_view("blocked", missing, pulls=()), rows={}, registered=())
    assert work_status(card).kind == YOUR_TURN
    assert NO_PULL_STEP in _page(card, "more") and NO_PULL_STEP not in _page(card)
    app = _app(tmp_path)
    state = app.state.app_state
    session = state.sessions["claude_code:test:worker"]

    def current():
        return replace(card, attention=_attention(app, _insight().insights, None, {}))

    session.last_role, session.last_text, session.last_event_seq = "agent", question, 1
    asked = TranscriptEvent(1, "assistant", question, question=question)
    state.reconcile_open_question(session, (asked,))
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
    assert work_status(current()).kind == YOUR_TURN


def test_a_first_sentence_ends_at_its_stop_or_is_cut():
    told = first_sentence("Tap it, e.g. on v1.2. Then wait.")
    assert told == ("Tap it, e.g. on v1.2.", "Then wait.")
    long = "word " * 60
    head, rest = first_sentence(long)
    assert head.endswith("…") and len(head) <= 161 and rest.startswith("word")


def test_a_date_the_owner_set_holds_the_controllers_ask_until_then():
    from datetime import UTC, datetime, timedelta


    until = datetime.now(UTC) + timedelta(days=2)
    card = replace(
        _card(_view("blocked", PRESS, ready=3)),
        date=WorkDate(WORK.work_id, until.isoformat(), until),
    )
    assert front_row(card, current=True).section == IN_PROGRESS
    # The page says until when, whoever acts next (#6070).
    for blocker in (PRESS, FAILED):
        dated = replace(_card(_view("blocked", blocker, ready=3)), date=card.date)
        assert "Waiting until" in _page(dated)


def test_a_bare_blocked_says_what_it_waits_for():
    """#6070: the agent's own next step is left to the ⋯ panel, but "Blocked" needs its reason."""
    blocked = _page(_card(_view("blocked", TESTS)))
    assert "Blocked" in blocked and "tests running" in blocked
    assert "tests running" not in _page(_card(_view("in review", TESTS)))


@pytest.mark.parametrize("interaction", ["", "question", "command_approval"])
def test_a_completed_work_still_shows_what_its_chat_asks(interaction):
    """#6078: the agent asked right after the live check that completed its Work, and the front
    page said only Completed."""
    ask = _ask(interaction, asks=interaction != "command_approval")
    card = replace(
        _card(_view("completed"), attention=(ask,)), work_state="done", awaiting_finish=True
    )
    row = front_row(card, current=False)
    assert row.section == NEEDS_YOU and row.attention.category == NEEDS_ANSWER
    assert "Which branch?" in work_status(card).summary
    # The card goes once it is answered (a question in the chat's text also once the chat is
    # opened, #5998), and the Work is finished again.
    assert front_row(replace(card, attention=()), current=False).section == FINISHED


def test_a_completed_work_still_shows_what_its_agent_listed_and_finish_drops_it():
    """#6393: a listed question outlives the Work, with Finish beside it. An open Work has no
    Finish, and a completed one with nothing listed is finished."""
    asked = ("Shall I file an issue?",)
    card = replace(_card(_view("completed")), work_state="done", person_items=asked)
    row = front_row(card, current=False)
    assert (row.section, row.status.kind) == (NEEDS_YOU, PERSON_STEPS)
    assert row.attention.reason == asked[0] and "Finish" in row.status.you
    assert [b.action for b in buttons(card, row.attention)] == ["open", "finish"]
    assert front_row(replace(card, person_items=()), current=False).section == FINISHED
    going = replace(_card(_view("blocked", ("draft", LINK, "agent", ""))), person_items=asked)
    row = front_row(going, current=True)
    assert "finish" not in [b.action for b in buttons(going, row.attention)]


def test_each_question_listed_on_a_closing_or_completed_work_notifies_once(tmp_path):
    """#6598: one listed seconds before the Work completed, and the next one after the person
    answered it there, each notify once."""
    from agentdeck.db import Db

    app = SimpleNamespace(state=SimpleNamespace(control_db=Db(tmp_path / "control.sqlite3")))
    now = datetime.now(UTC)
    app.state.control_db.start_work_stops(now - timedelta(days=9))
    sent, bodies = set(), []

    def tick(second, *asked, status="completed"):
        nonlocal sent
        at = now + timedelta(seconds=second)
        card = replace(_card(_view(status)), person_items=asked, last_activity=at)
        if status == "completed":
            card = replace(card, work_state="done")
        rows = work_view._mark_stops(app, [front_row(card, current=False)], at)
        needing = tuple(row for row in rows if row.section == NEEDS_YOU)
        view = SimpleNamespace(front=FrontSections(needs_you=needing), degraded=())
        sends, sent = work_view.needs_you_pushes(view, sent, now=at)
        bodies.extend(item.body for item in sends)
        return len(bodies)

    assert tick(0, status="working") == 0
    assert tick(3) == 0  # completed, its question not read yet
    assert tick(6, "Shall I file an issue?") == 1
    assert tick(60, "Shall I file an issue?") == 1
    assert tick(700) == 1  # the person answered: their message cleared the list
    assert tick(800, "Shall I fix the grading?") == 2
    assert tick(900, "Shall I fix the grading?") == 2
    assert "file an issue" in bodies[0] and "fix the grading" in bodies[1]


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
    # The Controller's own facts win over the cache; a size read at another head goes.
    cached = card.outputs[0]
    merged = _linked_output(cv.Pull(LINK, "MERGED", False, "f" * 40, "main"), cached)
    assert (merged.state, merged.head, merged.base) == ("merged", "f" * 40, "main")
    assert merged.additions is None and merged.files is None and not merged.file_list
    same = _linked_output(cv.Pull(LINK, "OPEN", True, cached.head, "master"), cached)
    assert (same.state, same.draft) == ("open", True)
    assert same.additions == cached.additions
    # Same head, but retargeted, or settled: the size stays.
    for pull in (
        cv.Pull(LINK, "OPEN", False, cached.head, "release"),
        cv.Pull(LINK, "MERGED", False, cached.head, "master"),
        cv.Pull(LINK, "CLOSED", False, cached.head, "master"),
    ):
        kept = _linked_output(pull, cached)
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


def test_an_old_pages_it_works_records_nothing(tmp_path, monkeypatch):
    """#6257: no Work waits for a try any more; a press left on an open page is refused, and
    one from before keeps its name in the Work's history."""
    app, gh, _ = _route_app(tmp_path, monkeypatch, lambda: _card(_view("completing")))

    response = _post(_client(app), TRIED_OK)

    assert response.status_code == 422 and "not a Work action" in response.text
    assert gh.calls == [] and app.state.control_db.work_live_check(WORK.work_id) is None
    assert LABELS[TRIED_OK] == "Works, close"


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
    continue_chat(app.state.budget_db, old_key, new_key)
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
        names = ("needs_you", "active", "waiting", "finished")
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


# --- the last known state, while the Controller does not answer (#6699) -------------------------


def _controller_app():
    settings = SimpleNamespace(
        enabled=True, repositories=(SimpleNamespace(repository=WORK.repository),)
    )
    return SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(work_controller=settings)))


async def _down(_app, _ids):
    raise TimeoutError


def _answers(raw):
    async def call(_app, ids):
        return dict.fromkeys(ids, raw)

    return call


WAITS = {
    "status": "waiting for Merge",
    "ready_seq": 3,
    "links": [LINK],
    "blockers": [dict(zip(("cause", "subject", "party", "next_step"), PRESS, strict=True))],
}


def test_a_failed_read_keeps_the_last_state_marked_until_it_is_too_old(monkeypatch, caplog):
    app = _controller_app()

    def read(call):
        monkeypatch.setattr(cv, "_call", call)
        asyncio.run(cv.read_views(app, [WORK.work_id]))
        return cv.view_of(app, WORK.work_id)

    fresh = read(_answers(WAITS))
    assert fresh.known and fresh.old_since is None
    at = app.state.controller_views_read[WORK.work_id]
    for _ in range(2):  # the age is the good read's, however many fail after it
        assert read(_down) == replace(fresh, old_since=at)
    assert "could not be read: TimeoutError" in caplog.text
    assert read(_answers(WAITS)) == fresh

    began = datetime.now(UTC)
    for age, kept in (
        (cv.KEPT_FOR - timedelta(seconds=1), True),
        (cv.KEPT_FOR, False),
        (cv.KEPT_FOR + timedelta(seconds=1), False),
    ):
        shown = cv._kept(fresh, began - age, began, began)
        assert (shown == cv.unknown(cv.UNREACHABLE)) is not kept, age

    # Not decided, never read: nothing to keep. Never ran shows no state of the Controller's.
    assert read(_answers(None)) == cv.unknown(cv.COLD)
    assert read(_down) == cv.unknown(cv.UNREACHABLE)
    assert read(_answers({"not_run": True})) == read(_down) == cv.unknown(cv.NOT_RUN)


def test_a_failed_read_never_ages_an_answer_that_came_while_it_ran(monkeypatch):
    app = _controller_app()

    async def slow(_app, _ids):
        monkeypatch.setattr(cv, "_call", _answers(WAITS))
        await cv.read_views(app, [WORK.work_id])
        raise TimeoutError

    monkeypatch.setattr(cv, "_call", slow)
    asyncio.run(cv.read_views(app, [WORK.work_id]))
    shown = cv.view_of(app, WORK.work_id)
    assert shown.known and shown.old_since is None


def test_only_the_works_whose_part_of_the_read_failed_are_old(monkeypatch):
    app = _controller_app()
    ids = [f"github_issue:{WORK.repository}#{n}" for n in (1, 2)]
    monkeypatch.setattr(cv, "CHUNK", 1)
    monkeypatch.setattr(cv, "_call", _answers(WAITS))
    asyncio.run(cv.read_views(app, ids))

    async def first_only(_app, asked):
        if asked == ids[:1]:
            return dict.fromkeys(asked, WAITS)
        raise TimeoutError

    monkeypatch.setattr(cv, "_call", first_only)
    asyncio.run(cv.read_views(app, ids))
    assert [cv.view_of(app, w).old_since is None for w in ids] == [True, False]


def _rows_markup(card, row):
    from fastapi.templating import Jinja2Templates

    from agentdeck.web import render

    templates = Jinja2Templates(directory=str(Path(render.__file__).parent / "templates"))
    render.register_filters(templates)
    front = templates.get_template("partials/work_front.html").make_module(
        {"work_overview": SimpleNamespace(front=front_sections([row]))}
    )
    chats = templates.get_template("partials/chat_rows.html").module
    ref = WorkRef(WORK.repository, 1)
    line = work_tree.tree_line(ref, ref, title="Part", state="open", row=row, href="#")
    tree = work_tree.WorkTree(children=(line,))
    return {
        "inbox": str(front.card(row)),
        "messenger": str(chats.row(work_chats.chat_row(row), "r")),
        "page": _page(card),
        "sub-issues": _page(card, "tree", tree),
        "parts menu": _page(card, "epic", tree),
    }


@pytest.mark.parametrize(
    "view",
    [
        _view("waiting for Merge", PRESS, ready=3),
        replace(_view("in review", ready=3), early_merge=True),
        _view("blocked", ACTION),
        _view("completed"),
    ],
    ids=["press", "early", "live-check", "completed"],
)
def test_an_old_state_keeps_its_place_says_its_age_and_offers_no_merge(view):
    old = replace(view, old_since=_NOW)
    was, card = _card(view), _card(old)
    before, row = front_row(was, current=True), front_row(card, current=True)
    assert (row.section, work_status(card)) == (before.section, work_status(was))
    assert getattr(row.attention, "category", None) == getattr(before.attention, "category", None)
    assert row.revision != before.revision

    now_shown = _rows_markup(was, before)
    for place, html in _rows_markup(card, row).items():
        assert "last known" in html.lower() and _NOW.isoformat() in html, place
        assert "last known" not in now_shown[place].lower(), place
        assert 'data-front-action="merge"' not in html, place
    assert MERGE not in {b.action for b in buttons(card, row.attention, page=True)}
    assert not old.close_left

    answer = asyncio.run(_controller_json(None, WORK, card))
    assert (answer["known"], answer["status"]) == (True, view.status)
    assert answer["last_known_at"] == _NOW.isoformat()


def test_an_old_state_offers_no_finish_and_no_close(tmp_path, monkeypatch):
    from agentdeck.work_actions import finish_control
    from agentdeck.work_attention import CLOSE, FINISH, ISSUE_CLOSED

    def closing(view, **changed):
        # Its closed issue waits for Finish, as a completed Work's agent left a step.
        changed = {"work_state": "done", "awaiting_finish": True, **changed}
        card = replace(_card(view, rows={PR.lower(): _row("merged")}), **changed)
        return card, front_row(card, current=True)

    fresh = _view("completed", pulls=((LINK, "merged"),))
    old = replace(fresh, old_since=_NOW)
    steps = {"person_items": ("log in",)}
    card, row = closing(fresh, **steps)
    assert FINISH in row.attention.actions
    card, row = closing(old, **steps)
    assert FINISH not in row.attention.actions and finish_control(card, row.attention) is None

    waiting = SimpleNamespace(category=ISSUE_CLOSED, actions=(FINISH,))
    for view, offered in ((fresh, True), (old, False), (cv.unknown(cv.UNREACHABLE), False)):
        card, row = closing(view)
        assert bool(replace(row, attention=waiting).finish_all_id) is offered
        merged = replace(card, work_state="open", awaiting_finish=False, attention=(_ask(),))
        asked = operator_attention(merged, work_status(merged))
        assert (CLOSE in asked.actions) is offered

    # A press left on an open page, too, also once the state is too old to show.
    app, _gh, holder = _route_app(tmp_path, monkeypatch, lambda: closing(old)[0])
    url = f"/works/{WORK.work_id.replace('#', '%23')}/visibility"
    for view in (old, cv.unknown(cv.UNREACHABLE)):
        holder["card"] = closing(view)[0]
        answer = _client(app).post(url, data={"action": "finish"})
        assert answer.status_code == 409 and "does not answer" in answer.text
    assert app.state.control_db.work_signoffs() == {}


def test_a_work_page_built_during_a_silence_is_built_again_after_a_while():
    """The Controller's answer moves no key of the page, so the page asks again itself."""
    fresh = _view("working")
    for view, silent in (
        (fresh, False),
        (replace(fresh, old_since=_NOW), True),
        (cv.unknown(cv.UNREACHABLE), True),
        (cv.unknown(cv.COLD), False),
    ):
        build = routes_works.WorkPageBuild(("k",), (), {}, card=_card(view))
        assert build.stands(("k",)) and not build.stands(("other",))
        waited = work_view.SILENT_RETRY.total_seconds() + 1
        later = replace(build, built_s=build.built_s - waited)
        assert later.stands(("k",)) is not silent


def test_an_old_state_never_newly_says_the_agent_stopped():
    """Nor is the agent asked: ``_settled`` holds the Work before its ask."""
    idle = _view("working", ("needs Ready", WORK.work_id, "agent", "report Ready"))
    old = _card(replace(idle, old_since=_NOW))
    assert work_status(old).kind == YOUR_TURN
    app = SimpleNamespace(state=SimpleNamespace(work_status_points={}))
    held = work_view._settled(app, old)
    assert work_status(held).kind == AGENT_IDLE and held.ask_stopped is None
    logged = SimpleNamespace(kind=YOUR_TURN, section=NEEDS_YOU)
    app.state.work_status_points = {WORK.work_id: logged}
    assert work_status(work_view._settled(app, old)).kind == YOUR_TURN
